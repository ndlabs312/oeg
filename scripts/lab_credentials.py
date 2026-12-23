"""Credentials for the GNS3 lab scripts, read at run time and never stored here."""
import configparser
import os
import sys
from pathlib import Path

GNS3_CONF = Path.home() / ".config/GNS3/2.2/gns3_server.conf"


def gns3_password() -> str:
    """OEG_GNS3_PASSWORD, else the local GNS3 server's own configuration."""
    value = os.environ.get("OEG_GNS3_PASSWORD")
    if value:
        return value
    conf = configparser.ConfigParser(interpolation=None)
    conf.read(GNS3_CONF)
    value = conf.get("Server", "password", fallback="")
    if not value:
        sys.exit(f"Set OEG_GNS3_PASSWORD (no password found in {GNS3_CONF})")
    return value


def console_password() -> str:
    """The lab guest's admin password, chosen by the operator for each lab."""
    value = os.environ.get("OEG_LAB_PASSWORD")
    if not value:
        sys.exit("Set OEG_LAB_PASSWORD to the lab guest's admin password")
    return value
