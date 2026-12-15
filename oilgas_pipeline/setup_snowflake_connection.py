"""Create a key-pair Snowflake connection for this project, without passwords in any file or chat.

    python setup_snowflake_connection.py --account ORGNAME-ACCOUNTNAME --user YOUR_USER [--warehouse COMPUTE_WH] --role OILGAS_DEV_AUTHOR

It does four things:
1. Creates an RSA key pair in your Snowflake config folder. An existing key is reused.
2. Adds an [oilgas_demo] section to connections.toml. An existing section is left untouched.
3. Prints one ALTER USER statement. Run it once in a Snowsight worksheet to register the public key.
4. Prints the setx lines that dbt's profile (dbt/profiles.yml) reads for the same connection.

To switch to a new Snowflake account, set SNOWFLAKE_HOME to a new, empty folder first, so the
old account's [oilgas_demo] section and key are left as they are.

The private key never leaves this computer. Keep the folder private and do not commit the key.
The config folder is %USERPROFILE%\\.snowflake, or SNOWFLAKE_HOME when that is set.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

SECTION = "oilgas_demo"


def snowflake_home() -> Path:
    return Path(os.environ.get("SNOWFLAKE_HOME") or Path.home() / ".snowflake")


def load_or_create_key(path: Path):
    if path.exists():
        return serialization.load_pem_private_key(path.read_bytes(), password=None), False
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return key, True


def public_key_body(key) -> str:
    pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return "".join(line for line in pem.splitlines() if "-----" not in line)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account", required=True, help="Account identifier, such as MYORG-MYACCOUNT")
    ap.add_argument("--user", required=True)
    ap.add_argument("--warehouse", default="COMPUTE_WH")
    ap.add_argument("--role", required=True)
    args = ap.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", args.account) or not re.fullmatch(r"[A-Za-z0-9_.@\-]+", args.user):
        sys.exit("Account and user may contain only letters, digits, '.', '_', '-' and, for the user, '@'.")
    if not re.fullmatch(r"OILGAS_[A-Z0-9_]+", args.role) or not re.fullmatch(r"[A-Za-z0-9_]+", args.warehouse):
        ap.error("Specify a project role and a simple warehouse name")
    home = snowflake_home()
    home.mkdir(parents=True, exist_ok=True)
    key_path = home / "oilgas_demo_rsa_key.p8"
    key, created = load_or_create_key(key_path)
    print(("Created" if created else "Reusing") + f" private key: {key_path}")
    toml = home / "connections.toml"
    existing = toml.read_text(encoding="utf-8") if toml.exists() else ""
    if re.search(rf"^\[{SECTION}\]\s*$", existing, flags=re.M):
        old = re.search(rf"^\[{SECTION}\]\s*$[^\[]*?^account\s*=\s*\"([^\"]*)\"", existing, flags=re.M | re.S)
        print(f"{toml} already has [{SECTION}]; left unchanged.")
        if old and old.group(1).upper() != args.account.upper():
            print(f"WARNING: that section points at account {old.group(1)}, not {args.account}. To use the new account, set SNOWFLAKE_HOME to a new folder and run this again.")
    else:
        block = (f"\n[{SECTION}]\naccount = \"{args.account}\"\nuser = \"{args.user}\"\nauthenticator = \"SNOWFLAKE_JWT\"\n"
                 f"private_key_file = \"{key_path.as_posix()}\"\nwarehouse = \"{args.warehouse}\"\nrole = \"{args.role}\"\n")
        with open(toml, "a", encoding="utf-8") as f:
            f.write(block)
        print(f"Added [{SECTION}] to {toml}")
    print("\nRun this once in a Snowsight worksheet, signed in as that user or as ACCOUNTADMIN:\n")
    print(f"ALTER USER \"{args.user.upper()}\" SET RSA_PUBLIC_KEY='{public_key_body(key)}';\n")
    print("Then test: .\\.venv\\Scripts\\python.exe -X utf8 load_snowflake.py check")
    print("\nFor dbt (silver and gold), run these once, then open a new terminal:\n")
    for name, value in (("SNOWFLAKE_ACCOUNT", args.account), ("SNOWFLAKE_USER", args.user), ("SNOWFLAKE_PRIVATE_KEY_PATH", key_path.as_posix()), ("SNOWFLAKE_WAREHOUSE", args.warehouse), ("SNOWFLAKE_ROLE", args.role)):
        print(f'setx {name} "{value}"')


if __name__ == "__main__":
    main()
