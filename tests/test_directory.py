import copy
import json
from pathlib import Path

import pytest

from switchboard_sdk.directory import Agent, Directory, DirectoryError, Person
from switchboard_sdk.auth.tiers import Tier

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "config" / "directory.example.json"


def agent(name="Operator", extension="0", **extra):
    base = {
        "name": name,
        "extension": extension,
        "voice_id": "voice-operator-example",
        "persona": "Example persona.",
        "chat_username": name.lower().replace(" ", "-") + "-bot",
        "known_tier_allowed": True,
        "capabilities": "Example capabilities.",
    }
    base.update(extra)
    return base


def person(username="alex.example", phone="+15550100001", tier="admin"):
    return {
        "username": username,
        "display_name": username.replace(".", " ").title(),
        "phone": phone,
        "tier": tier,
    }


def data():
    return {
        "agents": [
            agent(aliases=["switchboard", "front desk"]),
            agent("Example Helper", "101", aliases=["helper"]),
            agent("Example-Ops", "102", known_tier_allowed=False),
        ],
        "people": [
            person(),
            person("sam.sample", "+15550100002", "known"),
        ],
    }


@pytest.fixture
def directory():
    return Directory.from_dict(data())


# --- construction ---------------------------------------------------------


def test_from_dict_builds_frozen_agents_and_people(directory):
    assert isinstance(directory.agents, tuple)
    assert isinstance(directory.people, tuple)
    assert [a.name for a in directory.agents] == ["Operator", "Example Helper", "Example-Ops"]
    ops = directory.agents[2]
    assert ops == Agent(
        name="Example-Ops",
        extension="102",
        voice_id="voice-operator-example",
        persona="Example persona.",
        chat_username="example-ops-bot",
        known_tier_allowed=False,
        capabilities="Example capabilities.",
    )
    assert directory.people[0] == Person(
        username="alex.example",
        display_name="Alex Example",
        phone="+15550100001",
        tier=Tier.ADMIN,
    )
    assert directory.people[1].tier is Tier.KNOWN
    with pytest.raises(AttributeError):
        ops.name = "x"
    with pytest.raises(AttributeError):
        directory.people[0].tier = Tier.ADMIN_DESTRUCTIVE


def test_load_reads_json_file(tmp_path):
    path = tmp_path / "directory.json"
    path.write_text(json.dumps(data()))
    from_path, from_str = Directory.load(path), Directory.load(str(path))
    assert from_path.agents == from_str.agents == Directory.from_dict(data()).agents
    assert from_path.people == from_str.people == Directory.from_dict(data()).people
    assert from_path.operator().name == "Operator"


def test_load_rejects_invalid_json(tmp_path):
    path = tmp_path / "directory.json"
    path.write_text("{not json")
    with pytest.raises(DirectoryError, match="JSON"):
        Directory.load(path)


def test_example_file_loads():
    d = Directory.load(EXAMPLE)
    assert d.operator().extension == "0"
    assert d.agent_by_extension("101") is not None
    assert d.agent_by_extension("102") is not None
    assert d.people
    for p in d.people:
        assert p.phone.startswith("+1555010")
        assert d.person_by_phone(p.phone) is p


# --- lookups --------------------------------------------------------------


def test_agent_by_extension(directory):
    assert directory.agent_by_extension("101").name == "Example Helper"
    assert directory.agent_by_extension("0").name == "Operator"
    assert directory.agent_by_extension(" 102 ").name == "Example-Ops"
    assert directory.agent_by_extension("999") is None
    assert directory.agent_by_extension("") is None


def test_operator_is_extension_zero(directory):
    assert directory.operator() is directory.agent_by_extension("0")


@pytest.mark.parametrize(
    "spoken",
    [
        "Example Helper",
        "example helper",
        "EXAMPLE HELPER",
        "examplehelper",
        "example-helper",
        "example_helper",
        "  Example   Helper ",
        "helper",
        "HELPER",
    ],
)
def test_agent_by_name_variants(directory, spoken):
    assert directory.agent_by_name(spoken).extension == "101"


@pytest.mark.parametrize("spoken", ["example ops", "Example-Ops", "example_ops", "EXAMPLEOPS"])
def test_agent_by_name_ignores_separators_in_configured_name(directory, spoken):
    assert directory.agent_by_name(spoken).extension == "102"


@pytest.mark.parametrize("spoken", ["front desk", "Front-Desk", "frontdesk", "FRONT_DESK", "switchboard"])
def test_agent_by_name_matches_aliases(directory, spoken):
    assert directory.agent_by_name(spoken).extension == "0"


@pytest.mark.parametrize("spoken", ["", "   ", "-_-", "nobody", "example"])
def test_agent_by_name_unknown_returns_none(directory, spoken):
    assert directory.agent_by_name(spoken) is None


@pytest.mark.parametrize(
    "phone",
    [
        "+15550100001",
        "+1 555 010 0001",
        "+1-555-010-0001",
        "+1 (555) 010-0001",
        " +1 [555] 010 0001 ",
    ],
)
def test_person_by_phone_normalises(directory, phone):
    assert directory.person_by_phone(phone).username == "alex.example"


@pytest.mark.parametrize(
    "phone",
    [
        "anonymous",
        "Anonymous",
        "",
        "   ",
        "+15550100099",  # well-formed but not listed
        "15550100001",  # no plus
        "+1555",  # too short
        "+1555010000155501000",  # too long
        "+1555010000a",
        "++15550100001",
        "+1.555.010.0001",
        "restricted",
    ],
)
def test_person_by_phone_returns_none(directory, phone):
    assert directory.person_by_phone(phone) is None


def test_person_by_phone_none_input(directory):
    assert directory.person_by_phone(None) is None


# --- validation -----------------------------------------------------------


def bad(mutate):
    d = copy.deepcopy(data())
    mutate(d)
    return d


def test_duplicate_extension():
    d = bad(lambda d: d["agents"][2].update(extension="101"))
    with pytest.raises(DirectoryError, match=r"duplicate extension.*101"):
        Directory.from_dict(d)


def test_duplicate_phone():
    d = bad(lambda d: d["people"][1].update(phone="+15550100001"))
    with pytest.raises(DirectoryError, match=r"duplicate phone.*\+15550100001"):
        Directory.from_dict(d)


@pytest.mark.parametrize("ext", ["10a", "", "1 01", "#1", "-1", "١٠١"])
def test_extension_not_all_digits(ext):
    d = bad(lambda d: d["agents"][1].update(extension=ext))
    with pytest.raises(DirectoryError, match=r"extension.*digits"):
        Directory.from_dict(d)


@pytest.mark.parametrize(
    "phone",
    ["15550100001", "+1555", "+1555010000155501000", "+1 555 010 0001", "+1555010000x", "", "anonymous"],
)
def test_phone_not_e164(phone):
    d = bad(lambda d: d["people"][0].update(phone=phone))
    with pytest.raises(DirectoryError, match=r"phone.*E\.164"):
        Directory.from_dict(d)


def test_phone_length_bounds_accepted():
    d = bad(lambda d: d["people"][0].update(phone="+15550100"))  # 8 digits
    assert Directory.from_dict(d).people[0].phone == "+15550100"
    d = bad(lambda d: d["people"][0].update(phone="+155501000010000"))  # 15 digits
    assert Directory.from_dict(d).people[0].phone == "+155501000010000"


def test_no_operator():
    d = bad(lambda d: d["agents"].pop(0))
    with pytest.raises(DirectoryError, match=r'no agent with extension "0"'):
        Directory.from_dict(d)


@pytest.mark.parametrize("tier", ["anonymous", "admin_destructive", "root", "ADMIN", "", 2])
def test_unknown_tier(tier):
    d = bad(lambda d: d["people"][0].update(tier=tier))
    with pytest.raises(DirectoryError, match=r"unknown tier"):
        Directory.from_dict(d)


@pytest.mark.parametrize(
    "field",
    ["name", "extension", "voice_id", "persona", "chat_username", "known_tier_allowed", "capabilities"],
)
def test_missing_agent_field(field):
    d = bad(lambda d: d["agents"][1].pop(field))
    with pytest.raises(DirectoryError, match=rf"missing field.*{field}"):
        Directory.from_dict(d)


@pytest.mark.parametrize("field", ["username", "display_name", "phone", "tier"])
def test_missing_person_field(field):
    d = bad(lambda d: d["people"][1].pop(field))
    with pytest.raises(DirectoryError, match=rf"missing field.*{field}"):
        Directory.from_dict(d)


@pytest.mark.parametrize("field", ["agents", "people"])
def test_missing_top_level_field(field):
    d = bad(lambda d: d.pop(field))
    with pytest.raises(DirectoryError, match=rf"missing field.*{field}"):
        Directory.from_dict(d)


def test_aliases_are_optional():
    d = bad(lambda d: [a.pop("aliases", None) for a in d["agents"]])
    assert Directory.from_dict(d).agent_by_name("operator").extension == "0"


def test_wrong_types_are_rejected():
    with pytest.raises(DirectoryError, match="known_tier_allowed"):
        Directory.from_dict(bad(lambda d: d["agents"][1].update(known_tier_allowed="yes")))
    with pytest.raises(DirectoryError, match="extension"):
        Directory.from_dict(bad(lambda d: d["agents"][1].update(extension=101)))
    with pytest.raises(DirectoryError, match="aliases"):
        Directory.from_dict(bad(lambda d: d["agents"][1].update(aliases="helper")))
    with pytest.raises(DirectoryError):
        Directory.from_dict(["not", "a", "dict"])


def test_ambiguous_spoken_name_is_rejected():
    d = bad(lambda d: d["agents"][2].update(aliases=["Example_Helper"]))
    with pytest.raises(DirectoryError, match=r"duplicate name"):
        Directory.from_dict(d)


def test_directory_error_is_value_error():
    assert issubclass(DirectoryError, ValueError)


# --- phone PIN hash -------------------------------------------------------------------

FAKE_PIN_HASH = "pbkdf2_sha256$1000$" + "ab" * 16 + "$" + "cd" * 32


def test_pin_hash_is_optional_and_defaults_to_none(directory):
    assert all(p.pin_hash is None for p in directory.people)


def test_pin_hash_is_loaded_and_kept_out_of_repr():
    d = data()
    d["people"][0]["pin_hash"] = FAKE_PIN_HASH
    person = Directory.from_dict(d).person_by_phone(d["people"][0]["phone"])
    assert person.pin_hash == FAKE_PIN_HASH
    assert FAKE_PIN_HASH not in repr(person)
    assert "cdcd" not in repr(person)


def test_null_pin_hash_means_no_pin():
    d = data()
    d["people"][0]["pin_hash"] = None
    assert Directory.from_dict(d).people[0].pin_hash is None


@pytest.mark.parametrize("bad", ["", "4826", 4826, "pbkdf2_sha256$1000$zz$zz", "md5$1$00$00", ["x"]])
def test_malformed_pin_hash_is_rejected_without_echoing_it(bad):
    d = data()
    d["people"][0]["pin_hash"] = bad
    with pytest.raises(DirectoryError) as excinfo:
        Directory.from_dict(d)
    assert "pin_hash" in str(excinfo.value)
    if bad:
        assert str(bad) not in str(excinfo.value)


def test_same_username_on_several_numbers_each_with_the_pin_hash():
    d = data()
    first = dict(d["people"][0], pin_hash=FAKE_PIN_HASH)
    second = dict(first, phone="+15550100077")
    d["people"] = [first, second]
    directory = Directory.from_dict(d)
    a = directory.person_by_phone(first["phone"])
    b = directory.person_by_phone("+15550100077")
    assert a.username == b.username and a.pin_hash == b.pin_hash == FAKE_PIN_HASH


def test_names_for_lists_the_name_then_the_aliases(directory):
    helper = directory.agent_by_extension("101")
    assert directory.names_for(helper) == ("Example Helper", "helper")
    assert directory.names_for(directory.operator())[1:] == ("switchboard", "front desk")
