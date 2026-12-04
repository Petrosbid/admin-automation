"""Run python -m services.site_accounts to save a monitor account on Windows."""
from getpass import getpass

import win32cred

SITES = {
    "digimovie": ("https://digimoviez53.top", "/account/login"),
    "avamovie": ("https://avasaraw.top", "/sign-in/"),
}


def target(site):
    return "AutoMonitor/" + SITES[site][0]


def credentials(site):
    item = win32cred.CredRead(target(site), win32cred.CRED_TYPE_GENERIC)
    return item["UserName"], item["CredentialBlob"].decode("utf-16-le")


if __name__ == "__main__":
    from argparse import ArgumentParser

    parser = ArgumentParser(description="Save monitor credentials in Windows Credential Manager")
    parser.add_argument("site", choices=SITES)
    site = parser.parse_args().site
    username = input("Username / email: ").strip()
    password = getpass("Password: ")
    if not username or not password:
        parser.error("Both fields are required")
    win32cred.CredWrite(dict(Type=win32cred.CRED_TYPE_GENERIC, TargetName=target(site),
                             UserName=username, CredentialBlob=password,
                             Persist=win32cred.CRED_PERSIST_LOCAL_MACHINE))
    print("Account saved.")
