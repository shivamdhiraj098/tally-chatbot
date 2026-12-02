"""Security tests proving the Office Sync Agent can NEVER send write/edit/delete XML to Tally."""

import pytest

from sync_agent.agent import TallySyncAgent
from sync_agent.config import AgentConfig
from sync_agent.tally_xml import (
    ReadOnlyViolationError,
    assert_readonly_tally_xml,
    build_list_companies_xml,
    build_masters_xml,
    build_voucher_guids_xml,
    build_vouchers_xml,
)


def test_all_builtin_builders_pass_readonly_firewall():
    for xml in [
        build_list_companies_xml(),
        build_masters_xml("Test Company"),
        build_masters_xml("Test Company", min_alter_id=50),
        build_vouchers_xml("Test Company"),
        build_vouchers_xml("Test Company", min_alter_id=100),
        build_voucher_guids_xml("Test Company"),
    ]:
        assert_readonly_tally_xml(xml)


@pytest.mark.parametrize(
    "malicious_xml",
    [
        "<ENVELOPE><HEADER><TALLYREQUEST>Import</TALLYREQUEST></HEADER><BODY></BODY></ENVELOPE>",
        "<ENVELOPE><HEADER><TALLYREQUEST>Export</TALLYREQUEST></HEADER><BODY><IMPORTDATA></IMPORTDATA></BODY></ENVELOPE>",
        "<ENVELOPE><HEADER><TALLYREQUEST>Export</TALLYREQUEST></HEADER><BODY><TALLYMESSAGE><VOUCHER ACTION='Create'/></TALLYMESSAGE></BODY></ENVELOPE>",
        "<ENVELOPE><HEADER><TALLYREQUEST>Export</TALLYREQUEST></HEADER><BODY><VOUCHER ACTION='Delete'/></BODY></ENVELOPE>",
        "<ENVELOPE><HEADER><TALLYREQUEST>Export</TALLYREQUEST></HEADER><BODY><VOUCHER ACTION='Alter'/></BODY></ENVELOPE>",
        "<ENVELOPE><HEADER><TALLYREQUEST>Export</TALLYREQUEST></HEADER><BODY><VOUCHER ACTION='Cancel'/></BODY></ENVELOPE>",
        "<ENVELOPE><HEADER><TALLYREQUEST>Delete</TALLYREQUEST></HEADER></ENVELOPE>",
        "not even xml",
        "",
    ],
)
def test_readonly_firewall_blocks_every_write_or_corrupt_payload(malicious_xml):
    with pytest.raises(ReadOnlyViolationError):
        assert_readonly_tally_xml(malicious_xml)


def test_agent_query_tally_blocks_write_before_network_call():
    agent = TallySyncAgent(AgentConfig(tally_endpoints=["http://127.0.0.1:1"]))
    try:
        bad_xml = "<ENVELOPE><HEADER><TALLYREQUEST>Import</TALLYREQUEST></HEADER></ENVELOPE>"
        with pytest.raises(ReadOnlyViolationError):
            agent._query_tally("http://127.0.0.1:1", bad_xml, timeout=1.0)
    finally:
        agent.close()
