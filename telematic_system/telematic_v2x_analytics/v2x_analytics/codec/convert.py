"""asn1tools' decoded values -> plain Python data that json.dumps accepts.

The conversion follows the compiled ASN.1 type of each value, not the value's shape, so a
SEQUENCE OF two integers is never taken for a BIT STRING, nor hex-looking text for an OCTET
STRING:

  SEQUENCE       dict; absent OPTIONAL members are left out, DEFAULT values are filled in
  SEQUENCE OF    list
  CHOICE         [alternative name, value]; [None, None] for an alternative from a newer edition
  BIT STRING     [integer value, number of bits]
  OCTET STRING   lowercase hex
  open type      [type name, value] when its id is listed in message_ids.py, else hex
  anything else  unchanged (INTEGER, BOOLEAN, strings, ENUMERATED as its name)
"""

from __future__ import annotations

from binascii import hexlify

from . import message_ids

# An open type's content is selected by an id in the same SEQUENCE; asn1tools leaves it as bytes.
# (named type that holds the open type, its member) -> (id member, {id: type name})
OPEN_TYPE_IDS = {
    ("MessageFrame", "value"): ("messageId", message_ids.MSG_ID_TO_TYPE),
    ("BasicSafetyMessage", "partII-Value"): ("partII-Id", message_ids.BSM_PART_II),
    ("CooperativeControlMessage", "partII-Value"): ("partII-Id", message_ids.CCM_PART_II),
}


# every other kind of value is returned as asn1tools decoded it
CONVERTED_KINDS = {"Sequence", "SequenceOf", "Choice", "BitString", "OctetString", "OpenType", "Recursive"}


def _kind(type_node) -> str:
    return type(type_node).__name__


def _sequence_members(sequence_node) -> dict:
    members = list(sequence_node.root_members)
    for addition in sequence_node.additions or []:
        # a [[ ... ]] group holds its members; they decode as members of the sequence itself
        members.extend(addition.root_members if _kind(addition) == "AdditionGroup" else [addition])
    return {member.name: member for member in members}


def _choice_members(choice_node) -> dict:
    members = list(choice_node.root_index_to_member.values())
    members.extend((choice_node.additions_index_to_member or {}).values())
    return {member.name: member for member in members}


class DecodedValueConverter:
    """Needs the compiled spec: the content of an open type is decoded as a message of its own."""

    def __init__(self, spec):
        self.spec = spec
        # per type node, built on first use: rebuilding it for every value took as long as decoding
        self._members = {}

    def to_plain(self, type_node, value, enclosing: str):
        """enclosing: the named type the value is part of; it selects an open type's id table."""
        if value is None:
            return None
        kind = _kind(type_node)
        if kind == "Recursive":                     # a type that contains itself
            type_node = type_node._inner
            kind = _kind(type_node)

        if kind == "Sequence":
            return self._sequence_to_plain(type_node, value, enclosing)

        if kind == "SequenceOf":
            if _kind(type_node.element_type) not in CONVERTED_KINDS:
                return list(value)
            return [self.to_plain(type_node.element_type, item, enclosing) for item in value]

        if kind == "Choice":
            return self._choice_to_plain(type_node, value, enclosing)

        if kind == "BitString":
            data, number_of_bits = value            # the bits are left-aligned in the bytes
            as_integer = int.from_bytes(data, "big") >> (len(data) * 8 - number_of_bits) if number_of_bits else 0
            return [as_integer, number_of_bits]

        if kind in ("OctetString", "OpenType"):
            return hexlify(value).decode("ascii")

        return value

    def _sequence_to_plain(self, type_node, value: dict, enclosing: str) -> dict:
        members, own_name = self._members_of(type_node, _sequence_members)
        enclosing = own_name or enclosing
        plain = {}
        for name, member_value in value.items():
            member, member_kind = members[name]
            if member_kind not in CONVERTED_KINDS:
                plain[name] = member_value
            elif member_kind == "OpenType":
                plain[name] = self._open_type_to_plain(enclosing, name, value)
            else:
                plain[name] = self.to_plain(member, member_value, enclosing)
        return plain

    def _choice_to_plain(self, type_node, value, enclosing: str) -> list:
        name, chosen_value = value
        if name is None:                            # an alternative this spec's edition doesn't have
            return [None, None]
        members, own_name = self._members_of(type_node, _choice_members)
        return [name, self.to_plain(members[name][0], chosen_value, own_name or enclosing)]

    def _members_of(self, type_node, list_members) -> tuple[dict, str | None]:
        """({member name: (type node, kind)}, the node's own type name if it is a type of the spec)."""
        known = self._members.get(id(type_node))
        if known is None:
            members = {name: (member, _kind(member)) for name, member in list_members(type_node).items()}
            own_name = type_node.type_name if type_node.type_name in self.spec.types else None
            known = self._members[id(type_node)] = (members, own_name)
        return known

    def _open_type_to_plain(self, enclosing: str, name: str, sequence_value: dict):
        encoded = sequence_value[name]
        id_member, type_names = OPEN_TYPE_IDS.get((enclosing, name), (None, {}))
        type_name = type_names.get(sequence_value.get(id_member))
        if type_name is None:                       # unlisted id, e.g. a regional extension
            return hexlify(encoded).decode("ascii")
        decoded = self.spec.decode(type_name, encoded, check_constraints=True)     # as J2735Codec does for the frame
        return [type_name, self.to_plain(self.spec.types[type_name].type, decoded, type_name)]
