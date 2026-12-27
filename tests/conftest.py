"""Compatibility shims needed while collecting the test suite."""
import typing


if not hasattr(typing, "get_protocol_members"):
    def get_protocol_members(protocol):
        """Match Python 3.13 using its protocol attribute collector."""
        return frozenset(typing._get_protocol_attrs(protocol))

    typing.get_protocol_members = get_protocol_members
