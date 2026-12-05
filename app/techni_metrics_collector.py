#!/usr/bin/env python3

import argparse
import logging
import paramiko
import re
import socket
import sys
import time
import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from influxdb import InfluxDBClient
from influxdb.exceptions import InfluxDBClientError, InfluxDBServerError

default_config_file = "/config/config.yaml"

# Set up logger
logger = logging.getLogger(__file__)
logger.setLevel(logging.INFO)
ch = logging.StreamHandler()
ch.setLevel(logging.DEBUG)
fmt = logging.Formatter(
    fmt="%(asctime)s.%(msecs)03d - " + "%(levelname)s - %(message)s",
    datefmt="%Y/%m/%d %H:%M:%S",
)
ch.setFormatter(fmt)
logger.addHandler(ch)


def get_args():
    """Parse the command line options

    Returns argparse object
    """

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config",
        required=False,
        help="Config File " + "Default: (" + default_config_file + ")",
        default=default_config_file,
    )
    args = parser.parse_args()
    return args


def connect_ssh(host, user, password):
    """Open an SSH connection to the gateway.

    Returns SSHClient on success, None on failure.
    """
    # Note: AutoAddPolicy accepts any host key without verification.
    # This is acceptable for a trusted LAN gateway but would be insecure
    # on an untrusted network.
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(host, username=user, password=password, timeout=5)
        return ssh
    except (
        paramiko.ssh_exception.BadHostKeyException,
        paramiko.ssh_exception.AuthenticationException,
        paramiko.ssh_exception.SSHException,
    ) as e:
        logger.error("Login Failure: {}".format(str(e)))
    except socket.timeout:
        logger.error("timeout")
    except socket.error:
        logger.error("Connection Refused")
    return None


def run_cmd(ssh, command):
    """Run a command over an open SSH connection.

    Returns stdout as a string array, or None on failure.
    """
    try:
        _, stdout, stderr = ssh.exec_command(command)
        err = stderr.read().decode().strip()
        if err:
            logger.warning("stderr from '{}': {}".format(command, err))
        return stdout.readlines()
    except paramiko.ssh_exception.SSHException as e:
        logger.error("Command '{}' failed: {}".format(command, str(e)))
    return None


def load_yaml_file(yaml_file):
    """Load the config file info from the yaml

    Returns dict
    """
    result = None

    # Open the yaml file
    try:
        with open(yaml_file) as data_file:
            data = yaml.load(data_file, Loader=yaml.FullLoader)
        result = data
    except FileNotFoundError as e:
        logger.error("Could not open file: {} - {}".format(yaml_file, str(e)))
        sys.exit(1)
    return result


def get_wan_interface(ssh, gateway):
    """Work out which interface carries the WAN traffic.

    Order of preference:
      1. "WanInterface" in the Gateway config, if set
      2. The interface holding the default route on the gateway
      3. ptm0 (legacy VDSL default)

    Returns interface name string
    """
    configured = gateway.get("WanInterface")
    if configured:
        return configured

    result = run_cmd(ssh, "ip route show default")
    if result:
        for line in result:
            m = re.search(r"\bdev (\S+)", line)
            if m:
                return m.group(1)

    logger.warning("Could not determine WAN interface, falling back to ptm0")
    return "ptm0"


def parse_if_data(data, name):
    """Parse the output of ifconfig to get the interface counters

    Returns dict of data
    """
    interface = {}
    interface["name"] = name
    for line in data:
        # Get if_name, MAC
        # br-lan    Link encap:Ethernet  HWaddr A4:91:B1:64:21:72
        m = re.search(r"^([\w\-]+).*HWaddr ([a-fA-F0-9:]+)", line)
        if m:
            interface["if_name"] = m.group(1)
            interface["mac"] = m.group(2)

        # Get IP
        m = re.search(r"inet addr:([\d\.]+)", line)
        if m:
            interface["ip"] = m.group(1)

        # Get up/down status
        m = re.search(r"UP BROADCAST RUNNING", line)
        if m:
            interface["status"] = 1

        # Get RX packets, errors, drops
        # RX packets:54280044 errors:0 dropped:14834 overruns:0 frame:0
        m = re.search(r"RX packets:([\d]+) errors:([\d]+) dropped:([\d]+)", line)
        if m:
            interface["rx_packets"] = m.group(1)
            interface["rx_errors"] = m.group(2)
            interface["rx_dropped"] = m.group(3)

        # Get TX packets, errors, drops
        # TX packets:54280044 errors:0 dropped:14834 overruns:0 frame:0
        m = re.search(r"TX packets:([\d]+) errors:([\d]+) dropped:([\d]+)", line)
        if m:
            interface["tx_packets"] = m.group(1)
            interface["tx_errors"] = m.group(2)
            interface["tx_dropped"] = m.group(3)

        # Get bytes
        # RX bytes:16060081777 (14.9 GiB)  TX bytes:114602693632 (106.7 GiB)
        m = re.search(r"RX bytes:([\d]+).*TX bytes:([\d]+)", line)
        if m:
            interface["rx_bytes"] = m.group(1)
            interface["tx_bytes"] = m.group(2)

    if "status" not in interface:
        interface["status"] = 0

    return interface


def parse_dsl_data(data):
    """Parse the output of xdslctl to get the dsl stats

    Returns dict of data (empty if the line is not in sync)
    """
    dsl = {}

    for line in data:
        # Get Max Rates
        # Max:	Upstream rate = 29536 Kbps, Downstream rate = 56948 Kbps
        m = re.search(
            r"^Max:	Upstream rate = (\d+) Kbps, Downstream rate = (\d+) Kbps", line
        )
        if m:
            dsl["max_up_rate"] = int(m.group(1))
            dsl["max_down_rate"] = int(m.group(2))

        # Get Max Bearer Rate 0
        # Bearer:	0, Upstream rate = 22600 Kbps, Downstream rate = 56009 Kbps
        m = re.search(
            r"^Bearer:	0, Upstream rate = (\d+) Kbps, Downstream rate = (\d+) Kbps",
            line,
        )
        if m:
            dsl["bearer0_up_rate"] = int(m.group(1))
            dsl["bearer0_down_rate"] = int(m.group(2))

        # Get SNR
        # SNR (dB):	 5.9		 11.3
        # SNR (dB):\t 5.9\t\t 11.3\n
        m = re.search(r"SNR \(dB\):\t ([0-9\.]+)\t\t ([0-9\.]+)", line)
        if m:
            dsl["snr_down"] = float(m.group(1))
            dsl["snr_up"] = float(m.group(2))

        # Get Attn
        # Attn(dB):\t 20.0\t\t 0.0\n
        m = re.search(r"Attn\(dB\):\t ([0-9\.]+)\t\t ([0-9\.]+)", line)
        if m:
            dsl["attn_down"] = float(m.group(1))
            dsl["attn_up"] = float(m.group(2))

        # Get Power
        # Pwr(dBm):\t 14.3\t\t 7.6\n
        m = re.search(r"Pwr\(dBm\):\t ([0-9\.]+)\t\t ([0-9\.]+)", line)
        if m:
            dsl["pwr_down"] = float(m.group(1))
            dsl["pwr_up"] = float(m.group(2))

        # Get Link Uptime in seconds
        m = re.search(r"^AS:\s+([\d\.]+)", line)
        if m:
            dsl["link_uptime"] = int(m.group(1))

    return dsl


def prepare_if_data(if_data):
    """Prepare the parsed data into a data object that's ready to send to InfluxDB

    Returns dict of interface metrics to send to influxDB
    """

    status = "down"
    if if_data["status"]:
        status = "up"

    interface = {
        "measurement": "interface",
        "tags": {
            "name": if_data["name"],
            "ip": if_data.get("ip", "unknown"),
            "ifName": if_data.get("if_name", "unknown"),
            "ifStatus": status,
        },
        "fields": {
            "IfAdminStatus": int(if_data["status"]),
            "IfInOctets": int(if_data.get("rx_bytes", 0)),
            "IfInDiscards": int(if_data.get("rx_dropped", 0)),
            "IfInErrors": int(if_data.get("rx_errors", 0)),
            "IfInPackets": int(if_data.get("rx_packets", 0)),
            "IfOutOctets": int(if_data.get("tx_bytes", 0)),
            "IfOutDiscards": int(if_data.get("tx_dropped", 0)),
            "IfOutErrors": int(if_data.get("tx_errors", 0)),
            "IfOutPackets": int(if_data.get("tx_packets", 0)),
        },
    }
    return interface


def prepare_dsl_data(dsl_data):
    """Prepare the parsed data into a data object that's ready to send to InfluxDB

    Returns dict of interface metrics to send to influxDB
    """

    dsl = {"measurement": "dsl", "fields": dsl_data}
    return dsl


def poll(influx_client, gateway):
    """Poll the network device, send collected data to influxDB.

    Never raises: any failure is logged so the scheduler and container keep running.
    """
    try:
        _poll(influx_client, gateway)
    except Exception:
        logger.exception("Poll failed")


def _poll(influx_client, gateway):
    logger.info("Polling {}@{}".format(gateway["User"], gateway["Host"]))

    ssh = connect_ssh(gateway["Host"], gateway["User"], gateway["Password"])
    if ssh is None:
        return

    poll_dsl = gateway.get("PollDsl", True)

    try:
        wan_if = get_wan_interface(ssh, gateway)
        lan_result = run_cmd(ssh, "ifconfig br-lan")
        wan_result = run_cmd(ssh, "ifconfig {}".format(wan_if))
        dsl_result = run_cmd(ssh, "xdslctl info --stats") if poll_dsl else None
    finally:
        ssh.close()

    metrics = []
    # run_cmd returns [] (not None) when the interface doesn't exist,
    # so require some output before building a point.
    if lan_result:
        metrics.append(prepare_if_data(parse_if_data(lan_result, "lan")))

    if wan_result:
        metrics.append(prepare_if_data(parse_if_data(wan_result, "wan")))
    else:
        logger.warning("No data for WAN interface {}".format(wan_if))

    if dsl_result:
        dsl_data = parse_dsl_data(dsl_result)
        if dsl_data:
            metrics.append(prepare_dsl_data(dsl_data))
        else:
            logger.info("DSL not in sync, skipping dsl metrics")

    # InfluxDB rejects points with no fields; drop any that slipped through.
    metrics = [m for m in metrics if m.get("fields")]
    if not metrics:
        logger.warning("No metrics collected")
        return

    try:
        if influx_client.write_points(metrics):
            logger.info("Sending metrics to influxdb: successful")
        else:
            logger.info("Sending metrics to influxdb: failed")
    except (InfluxDBClientError, InfluxDBServerError) as e:
        logger.error("Sending metrics to influxdb failed: {}".format(e))


def main():
    # Get arguments
    args = get_args()
    # Load config file
    config = load_yaml_file(args.config)

    # Wait for InfluxDB to be ready, retrying with backoff (up to ~60 s total).
    influx_client = InfluxDBClient(
        host=config["InfluxDb"]["Host"], port=int(config["InfluxDb"]["Port"])
    )
    for attempt, delay in enumerate([5, 10, 15, 30], start=1):
        try:
            influx_client.ping()
            break
        except Exception:
            logger.info(
                "InfluxDB not ready (attempt %d), retrying in %ds…", attempt, delay
            )
            time.sleep(delay)
    influx_client.create_database(config["InfluxDb"]["Database"])
    influx_client.switch_database(config["InfluxDb"]["Database"])

    # Poll immediately so the first data point isn't delayed 5 minutes.
    poll(influx_client, config["Gateway"])

    # Create a scheduler, and run the poller every 5 minutes
    scheduler = BackgroundScheduler()
    scheduler.add_job(
        poll,
        "cron",
        minute="*/5",
        args=(influx_client, config["Gateway"]),
    )
    scheduler.start()

    # Execution will block here until Ctrl+C is pressed.
    try:
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()

    influx_client.close()


if __name__ == "__main__":
    main()
