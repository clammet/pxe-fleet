import argparse
import tarfile
from pathlib import Path

from .config import load
from .provision import build


def main():
    parser = argparse.ArgumentParser(description="Prepare a static MicroOS PXE bundle")
    parser.add_argument("--config", required=True, type=Path, help="fleet JSON file")
    parser.add_argument("--output", required=True, type=Path, help="new directory for the bundle")
    args = parser.parse_args()
    try:
        fleet = load(args.config)
        build(fleet, args.output)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"pxe-fleet: {error}\n")
    print(f"Published bundle to {args.output}")
    print(f"iPXE boot URL: {fleet.base_url}/boot.ipxe")


if __name__ == "__main__":
    main()
