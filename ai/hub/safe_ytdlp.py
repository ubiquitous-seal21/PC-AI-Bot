"""Run yt-dlp while rejecting DNS answers for non-public IP addresses."""
import ipaddress
import socket

_original_getaddrinfo = socket.getaddrinfo


def _public_getaddrinfo(host, port, *args, **kwargs):
    results = _original_getaddrinfo(host, port, *args, **kwargs)
    for result in results:
        address = ipaddress.ip_address(result[4][0].split("%", 1)[0])
        if not address.is_global:
            raise OSError("yt-dlp blocked a non-public network address")
    return results


def main():
    socket.getaddrinfo = _public_getaddrinfo
    from yt_dlp import main as yt_dlp_main
    yt_dlp_main()


if __name__ == "__main__":
    main()
