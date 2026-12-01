"""Local-only identity administration inside the protected FFA instance."""
import argparse
import json
from pathlib import Path

from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
from fat_fish.communication.registry import ProviderRegistry
from fat_fish.core.identity import IdentityDirectory, Role


def account(values):
    return Account(ProviderId(*values[:2]), values[2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("owner-providers")
    provision = commands.add_parser("provision")
    provision.add_argument("account", nargs=3, metavar="ACCOUNT", help="PLATFORM INSTANCE SUBJECT")
    provision.add_argument("role", choices=("member", "admin", "blocked"))
    invite = commands.add_parser("invite")
    invite.add_argument("existing", nargs=3)
    invite.add_argument("target", nargs=3)
    unlink = commands.add_parser("unlink")
    unlink.add_argument("account", nargs=3)
    room = commands.add_parser("room")
    room.add_argument("address", nargs=5, metavar="ADDRESS", help="PLATFORM INSTANCE BOT GROUP THREAD")
    room.add_argument("mode", choices=("mention", "smart", "open", "revoke"))
    room.add_argument("--member", action="append", default=[])
    commands.add_parser("memory-status")
    erasures = commands.add_parser("export-memory-erasures")
    erasures.add_argument("destination", type=Path)
    args = parser.parse_args()
    path = args.private.resolve(strict=True)
    if args.command == "memory-status":
        from fat_fish.memory.recovery import read_repository_status

        print(json.dumps(read_repository_status(path / "ffa-cognitive-memory.sqlite3"), ensure_ascii=False))
        return
    if args.command == "export-memory-erasures":
        from fat_fish.memory.recovery import export_checkpoint

        export_checkpoint(path / "ffa-cognitive-memory.sqlite3", args.destination)
        return
    if args.command == "owner-providers":
        registry = ProviderRegistry(path / "ffa-communication.json")
        providers = {address: definition for address, (definition, _, _) in registry.configured().items()
                     if definition.verification_capabilities}
        print(json.dumps([
            {"platform": address.platform, "instance": address.instance, "provider": definition.provider_id,
             "verification": sorted(definition.verification_capabilities)}
            for address, definition in providers.items()
        ], ensure_ascii=False))
        return
    directory = IdentityDirectory(path / "ffa-identities.sqlite3")
    owner = directory.owner_account()
    if owner is None:
        parser.error("Set up the owner first")
    if args.command == "provision":
        directory.provision(owner, account(args.account), Role[args.role.upper()])
    elif args.command == "invite":
        print(directory.invite(owner, account(args.existing), account(args.target)))
    elif args.command == "unlink":
        directory.unlink(owner, account(args.account))
    elif args.command == "room":
        platform, instance, bot, group, thread = args.address
        provider = ProviderId(platform, instance)
        conversation = Conversation(provider, bot, ChatKind.GROUP, group, thread)
        directory.set_room(owner, conversation, None if args.mode == "revoke" else args.mode,
                           [Account(provider, member) for member in args.member])
    else:
        parser.error("Command unavailable for this instance")


if __name__ == "__main__":
    main()
