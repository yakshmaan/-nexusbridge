"""
NexusBridge Phase 2 — Translator Tests
Run with: python3 -m pytest tests/ -v
"""
 
import pytest
from decimal import Decimal
import sys
from pathlib import Path
 
sys.path.insert(0, str(Path(__file__).parent.parent))
 
from ledger.translator import (
    ISO20022Translator,
    make_fednow_xml,
    MissingFieldError,
    CurrencyMismatchError,
    InvalidAmountError,
    TranslationError,
)
 
 
@pytest.fixture
def translator():
    return ISO20022Translator()
 
@pytest.fixture
def valid_xml():
    return make_fednow_xml(
        amount_usd="9.50",
        beneficiary_upi="freelancer@upi",
        platform="Upwork",
        debtor_name="John Smith",
    )
 
@pytest.fixture
def valid_result(translator, valid_xml):
    return translator.translate(valid_xml, Decimal("799.10"))
 
 
class TestParsing:
 
    def test_parses_amount(self, valid_result):
        assert valid_result.fednow_message.amount_usd == Decimal("9.50")
 
    def test_parses_currency(self, valid_result):
        assert valid_result.fednow_message.currency == "USD"
 
    def test_parses_debtor_name(self, valid_result):
        assert valid_result.fednow_message.debtor_name == "John Smith"
 
    def test_parses_beneficiary_upi(self, valid_result):
        assert valid_result.fednow_message.nexus_beneficiary_upi == "freelancer@upi"
 
    def test_parses_platform(self, valid_result):
        assert valid_result.fednow_message.nexus_platform == "Upwork"
 
    def test_parses_message_id(self, valid_result):
        assert valid_result.fednow_message.message_id.startswith("FEDNOW")
 
    def test_parses_end_to_end_id(self, valid_result):
        assert valid_result.fednow_message.end_to_end_id.startswith("E2E")
 
    def test_invalid_xml_returns_failure(self, translator):
        result = translator.translate("<broken xml", Decimal("100"))
        assert result.success is False
        assert "XML parse error" in result.error
 
 
class TestMapping:
 
    def test_upi_payload_created(self, valid_result):
        assert valid_result.upi_payload is not None
 
    def test_upi_currency_is_inr(self, valid_result):
        assert valid_result.upi_payload.currency == "INR"
 
    def test_upi_amount_is_inr_amount(self, valid_result):
        assert valid_result.upi_payload.amount == "799.10"
 
    def test_upi_payee_vpa_set(self, valid_result):
        assert valid_result.upi_payload.payee_vpa == "freelancer@upi"
 
    def test_upi_payer_vpa_is_nexusbridge(self, valid_result):
        assert valid_result.upi_payload.payer_vpa == "nexusbridge@axisbank"
 
    def test_upi_txn_id_starts_with_nxb(self, valid_result):
        assert valid_result.upi_payload.txn_id.startswith("NXB")
 
    def test_upi_ref_id_matches_e2e(self, valid_result):
        assert valid_result.upi_payload.txn_ref_id == valid_result.fednow_message.end_to_end_id
 
    def test_upi_originating_tx_id_set(self, valid_result):
        assert valid_result.upi_payload.originating_tx_id == valid_result.fednow_message.message_id
 
    def test_serializes_to_valid_json(self, translator, valid_result):
        import json
        json_str = translator.to_json(valid_result)
        parsed = json.loads(json_str)
        assert parsed["currency"] == "INR"
        assert parsed["payee_vpa"] == "freelancer@upi"
 
 
class TestValidation:
 
    def test_rejects_non_usd(self, translator):
        xml = make_fednow_xml(amount_usd="9.50", currency="EUR")
        result = translator.translate(xml, Decimal("900"))
        assert result.success is False
        assert "USD" in result.error
 
    def test_rejects_above_ceiling(self, translator):
        xml = make_fednow_xml(amount_usd="51.00")
        result = translator.translate(xml, Decimal("4300"))
        assert result.success is False
        assert "ceiling" in result.error
 
    def test_rejects_zero_amount(self, translator):
        xml = make_fednow_xml(amount_usd="0.00")
        result = translator.translate(xml, Decimal("0"))
        assert result.success is False
 
    def test_rejects_missing_upi_id(self, translator):
        xml = make_fednow_xml(beneficiary_upi="")
        # Override remittance to have no UPI
        xml = xml.replace("NEXUS|UPI:|PLATFORM:Upwork|Payment for services", "No routing info")
        result = translator.translate(xml, Decimal("799"))
        assert result.success is False
        assert "UPI" in result.error
 
    def test_rejects_invalid_upi_format(self, translator):
        xml = make_fednow_xml(beneficiary_upi="invalidupi")
        result = translator.translate(xml, Decimal("799"))
        assert result.success is False
 
 
class TestLatency:
 
    def test_translation_under_50ms(self, translator):
        xml = make_fednow_xml()
        result = translator.translate(xml, Decimal("799.10"))
        assert result.success is True
        assert result.total_ms < 50.0, f"Translation took {result.total_ms}ms — exceeds 50ms target"
 
    def test_parse_under_10ms(self, translator):
        xml = make_fednow_xml()
        result = translator.translate(xml, Decimal("799.10"))
        assert result.parse_ms < 10.0, f"Parse took {result.parse_ms}ms"
 
    def test_100_translations_under_50ms_each(self, translator):
        """Sustained throughput test."""
        import statistics
        times = []
        for i in range(100):
            xml = make_fednow_xml(amount_usd="9.50", beneficiary_upi=f"freelancer{i}@upi")
            result = translator.translate(xml, Decimal("799.10"))
            assert result.success is True
            times.append(result.total_ms)
 
        avg = statistics.mean(times)
        p99 = sorted(times)[98]
        assert avg < 10.0,  f"Average {avg:.2f}ms exceeds 10ms"
        assert p99 < 50.0,  f"P99 {p99:.2f}ms exceeds 50ms target"
 