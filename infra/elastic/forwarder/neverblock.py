"""자동으로 막으면 안 되는 주소. 전달 프로그램과 차단 서버가 같이 쓴다 (실험 020)."""
import ipaddress
import os
from pathlib import Path

Net = ipaddress.IPv4Network | ipaddress.IPv6Network
FILES = Path(os.environ.get("NEVER_BLOCK_DIR", "/never-block"))


def never_block() -> list[Net]:
    """쓸 때마다 다시 읽는다. 사람이 고치는 파일이라 틀릴 수 있고, 그러면 예외를 낸다. 그때는 새로 막지 않아야 한다."""
    lines = os.environ["NEVER_BLOCK"].split(",")
    for f in FILES.iterdir():
        if f.suffix == ".txt":
            lines += [x.partition("#")[0] for x in f.read_text(encoding="utf-8-sig").splitlines()]
    return [ipaddress.ip_network(x.strip(), strict=False) for x in lines if x.strip()]


def protected(target: str, nets: list[Net]) -> bool:
    net = ipaddress.ip_network(target)
    return any(n.version == net.version and n.overlaps(net) for n in nets)
