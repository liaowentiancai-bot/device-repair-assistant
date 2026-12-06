from urllib.parse import urlsplit


def local_endpoint(url: str, *, allow_container: bool = False) -> str:
    hosts = {"localhost": "127.0.0.1", "127.0.0.1": "127.0.0.1", "::1": "[::1]"}
    try:
        target = urlsplit(url)
        port = target.port
        host = hosts.get(target.hostname)
        if allow_container and target.hostname in {"ollama", "host.docker.internal"} and port == 11434:
            host = target.hostname
        valid = (
            target.scheme == "http" and host is not None and port != 0
            and target.username is None and target.password is None
            and target.path in {"", "/"} and not target.query and not target.fragment
            and not any(char.isspace() or ord(char) < 32 for char in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("模型端点必须是本机 Ollama 的 HTTP 根地址或允许的 Compose 服务。")
    return f"http://{host}" + (f":{port}" if port is not None else "")
