"""Beheer vanaf de commandline.

  python -m mcpgw.cli genkeys     # sleutels voor TOKEN_ENCRYPTION_KEY en SESSION_SECRET
  python -m mcpgw.cli list        # welke medewerker heeft welke dienst gekoppeld
"""
import os
import secrets
import sys

from cryptography.fernet import Fernet


def main(argv: list[str]) -> int:
    if argv[:1] == ["genkeys"]:
        print(f"TOKEN_ENCRYPTION_KEY={Fernet.generate_key().decode()}")
        print(f"SESSION_SECRET={secrets.token_urlsafe(48)}")
        return 0
    if argv[:1] == ["list"]:
        from .config import load_config
        from .store import Store
        cfg = load_config(os.environ.get("MCPGW_CONFIG", "/app/config.yaml"))
        store = Store(cfg.sqlite_path, cfg.encryption_key)
        creds, tokens = store.cred_status(), store.token_status()
        for u in store.list_users():
            linked = [s for s in cfg.services if (u["oid"], s) in creds or (u["oid"], s) in tokens]
            print(f"{u['upn']:<40} {', '.join(linked) or '-'}")
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
