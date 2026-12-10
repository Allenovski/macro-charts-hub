"""Compress the five arrays used by HK LEI without changing their dtypes."""
import argparse
from pathlib import Path

import numpy as np


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.source.resolve() == args.destination.resolve():
        parser.error("Use a distinct output file")
    with np.load(args.source, allow_pickle=False) as panel:
        fields = {name: panel[name] for name in ("dates", "tickers", "close", "adjclose", "volume")}
    shape = (len(fields["dates"]), len(fields["tickers"]))
    if any(fields[k].shape != shape for k in ("close", "adjclose", "volume")):
        raise ValueError("Panel dimensions do not match the date and ticker axes")
    with args.destination.open("xb") as dest:
        np.savez_compressed(dest, **fields)


if __name__ == "__main__":
    main()

