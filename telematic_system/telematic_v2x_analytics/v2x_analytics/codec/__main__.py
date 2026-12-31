"""Build the compiled J2735 spec file from the ASN.1 sources (see spec.py)."""

import argparse

from .spec import build


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("asn_dir", help="folder with the .asn files")
    parser.add_argument("out", help="spec file to write, e.g. J2735_2024.pkl")
    parser.add_argument("--edition", default="2024",
                        help="J2735 edition of the .asn files, stored in the spec file as a label "
                             "(checked with the 2020 and 2024 editions)")
    args = parser.parse_args()
    print(build(args.asn_dir, args.out, args.edition))


if __name__ == "__main__":
    main()
