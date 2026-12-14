"""aiocool: AIO liquid cooler and fan control for Linux and the BSDs."""
__version__ = "0.1.0"
DEFAULT_CONFIG = "/etc/aiocool/config.toml"
DEFAULT_SOCKET = "/var/run/aiocool.sock"  # /var/run exists on Linux (-> /run) and every BSD
