"""
NexusBridge Phase 2 — ISO 20022 → UPI Translator
Parses FedNow pacs.008 XML and maps to UPI-compatible JSON payload.
Target: sub-50ms end-to-end including ledger write.
"""
 
import xml.etree.ElementTree as ET
import json
import uuid
import time
import logging
from dataclasses import dataclass, field, asdict
from decimal import Decimal
from datetime import datetime, timezone
from typing import Optional
 
logger = logging.getLogger(__name__)
 
# ─────────────────────────────────────────────────────────────
# ISO 20022 NAMESPACE
# ─────────────────────────────────────────────────────────────
 
# FedNow uses pacs.008.001.08
PACS008_NS = {
    "doc": "urn:iso:std:iso:20022:tech:xsd:pacs.008.001.08",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
}
 
 
# ─────────────────────────────────────────────────────────────
# DATA CLASSES
# ─────────────────────────────────────────────────────────────
 
@dataclass
class FedNowMessage:
    """Parsed representation of a FedNow pacs.008 message."""
    # Message identifiers
    message_id: str
    creation_datetime: str
    instruction_id: str
    end_to_end_id: str
    tx_id: str
 
    # Amount
    amount_usd: Decimal
    currency: str  # should always be USD for FedNow
 
    # Debtor (US payer)
    debtor_name: str
    debtor_account: str
    debtor_routing_number: str
 
    # Creditor (Indian freelancer — NexusBridge Nostro)
    creditor_name: str
    creditor_account: str
 
    # Remittance info (platform metadata)
    remittance_info: str = ""
    purpose_code: str = "SVCS"  # Services
 
    # NexusBridge routing metadata (added by FedNow gateway)
    nexus_beneficiary_upi: str = ""
    nexus_platform: str = ""
 
 
@dataclass
class UPIPayload:
    """UPI-compatible JSON payload for NPCI payout API."""
    # UPI transaction fields
    txn_id: str                  # NexusBridge-generated
    txn_ref_id: str              # maps from FedNow end_to_end_id
    amount: str                  # INR, string per UPI spec
    currency: str = "INR"
    payer_vpa: str = "nexusbridge@axisbank"   # NexusBridge Vostro VPA
    payee_vpa: str = ""          # freelancer's UPI ID
    payee_name: str = ""
    purpose: str = "P2P"
    remarks: str = ""
    mcc: str = "0000"            # merchant category — P2P = 0000
 
    # Metadata NexusBridge attaches
    originating_tx_id: str = ""  # FedNow message_id
    platform: str = ""
    created_at: str = ""
 
 
@dataclass
class TranslationResult:
    """Full output of one translation pass."""
    success: bool
    fednow_message: Optional[FedNowMessage] = None
    upi_payload: Optional[UPIPayload] = None
    error: Optional[str] = None
    parse_ms: float = 0.0
    map_ms: float = 0.0
    total_ms: float = 0.0
 
 
# ─────────────────────────────────────────────────────────────
# EXCEPTIONS
# ─────────────────────────────────────────────────────────────
 
class TranslationError(Exception):
    pass
 
class MissingFieldError(TranslationError):
    pass
 
class CurrencyMismatchError(TranslationError):
    pass
 
class InvalidAmountError(TranslationError):
    pass
 
 
# ─────────────────────────────────────────────────────────────
# TRANSLATOR
# ─────────────────────────────────────────────────────────────
 
class ISO20022Translator:
    """
    High-performance ISO 20022 pacs.008 → UPI payload translator.
    Pure Python, no external deps, sub-50ms target.
    """
 
    # Micro-payment ceiling — anything above this is rejected
    # (NexusBridge Phase 1 targets sub-$50 gig payments)
    MAX_AMOUNT_USD = Decimal("50.00")
    MIN_AMOUNT_USD = Decimal("0.01")
 
    def translate(self, xml_str: str, inr_amount: Decimal) -> TranslationResult:
        """
        Full pipeline: parse XML → validate → map to UPI JSON.
        inr_amount: pre-calculated by FX engine, passed in for payload construction.
        """
        t_start = time.perf_counter()
 
        try:
            # ── Step 1: Parse XML ──────────────────────────
            t_parse = time.perf_counter()
            fednow_msg = self._parse_pacs008(xml_str)
            parse_ms = (time.perf_counter() - t_parse) * 1000
 
            # ── Step 2: Validate ───────────────────────────
            self._validate(fednow_msg)
 
            # ── Step 3: Map to UPI ─────────────────────────
            t_map = time.perf_counter()
            upi_payload = self._map_to_upi(fednow_msg, inr_amount)
            map_ms = (time.perf_counter() - t_map) * 1000
 
            total_ms = (time.perf_counter() - t_start) * 1000
 
            logger.info(
                f"Translated {fednow_msg.message_id} in {total_ms:.2f}ms "
                f"(parse={parse_ms:.2f}ms, map={map_ms:.2f}ms)"
            )
 
            return TranslationResult(
                success=True,
                fednow_message=fednow_msg,
                upi_payload=upi_payload,
                parse_ms=round(parse_ms, 3),
                map_ms=round(map_ms, 3),
                total_ms=round(total_ms, 3),
            )
 
        except TranslationError as e:
            total_ms = (time.perf_counter() - t_start) * 1000
            logger.error(f"Translation failed: {e}")
            return TranslationResult(
                success=False,
                error=str(e),
                total_ms=round(total_ms, 3),
            )
 
    def to_json(self, result: TranslationResult) -> str:
        """Serialize UPI payload to JSON string for NPCI API call."""
        if not result.success or result.upi_payload is None:
            raise TranslationError("Cannot serialize failed translation")
        payload = asdict(result.upi_payload)
        return json.dumps(payload, indent=2)
 
    # ─── PARSER ───────────────────────────────────────────────
 
    def _parse_pacs008(self, xml_str: str) -> FedNowMessage:
        """
        Parse ISO 20022 pacs.008.001.08 XML.
        Uses stdlib xml.etree — no lxml dependency, still fast enough.
        """
        try:
            root = ET.fromstring(xml_str.strip())
        except ET.ParseError as e:
            raise TranslationError(f"XML parse error: {e}")
 
        ns = PACS008_NS
 
        def find(path: str, parent=None) -> Optional[ET.Element]:
            node = parent if parent is not None else root
            return node.find(path, ns)
 
        def text(path: str, parent=None, required=True) -> str:
            el = find(path, parent)
            if el is None or el.text is None:
                if required:
                    raise MissingFieldError(f"Required field missing: {path}")
                return ""
            return el.text.strip()
 
        # Navigate to FIToFICstmrCdtTrf → GrpHdr and CdtTrfTxInf
        grp_hdr = find("doc:FIToFICstmrCdtTrf/doc:GrpHdr")
        tx_info = find("doc:FIToFICstmrCdtTrf/doc:CdtTrfTxInf")
 
        if grp_hdr is None:
            raise MissingFieldError("GrpHdr block missing from pacs.008")
        if tx_info is None:
            raise MissingFieldError("CdtTrfTxInf block missing from pacs.008")
 
        # Amount — extract value and currency attribute
        amt_el = find("doc:IntrBkSttlmAmt", tx_info)
        if amt_el is None:
            raise MissingFieldError("IntrBkSttlmAmt missing")
        try:
            amount = Decimal(amt_el.text.strip())
        except Exception:
            raise InvalidAmountError(f"Cannot parse amount: {amt_el.text!r}")
        currency = amt_el.get("Ccy", "USD")
 
        # Remittance info — NexusBridge uses this to pass UPI ID and platform
        rmt_inf = find("doc:RmtInf/doc:Ustrd", tx_info)
        remittance_raw = rmt_inf.text.strip() if rmt_inf is not None and rmt_inf.text else ""
 
        # Parse NexusBridge routing metadata from remittance field
        # Format: "NEXUS|UPI:freelancer@upi|PLATFORM:Upwork|NOTE:Payment for design work"
        nexus_upi = ""
        nexus_platform = ""
        if remittance_raw.startswith("NEXUS|"):
            for part in remittance_raw.split("|"):
                if part.startswith("UPI:"):
                    nexus_upi = part[4:]
                elif part.startswith("PLATFORM:"):
                    nexus_platform = part[9:]
 
        return FedNowMessage(
            message_id=text("doc:MsgId", grp_hdr),
            creation_datetime=text("doc:CreDtTm", grp_hdr),
            instruction_id=text("doc:PmtId/doc:InstrId", tx_info),
            end_to_end_id=text("doc:PmtId/doc:EndToEndId", tx_info),
            tx_id=text("doc:PmtId/doc:TxId", tx_info),
            amount_usd=amount,
            currency=currency,
            debtor_name=text("doc:Dbtr/doc:Nm", tx_info),
            debtor_account=text("doc:DbtrAcct/doc:Id/doc:Othr/doc:Id", tx_info),
            debtor_routing_number=text("doc:DbtrAgt/doc:FinInstnId/doc:ClrSysMmbId/doc:MmbId", tx_info, required=False),
            creditor_name=text("doc:Cdtr/doc:Nm", tx_info),
            creditor_account=text("doc:CdtrAcct/doc:Id/doc:Othr/doc:Id", tx_info, required=False),
            remittance_info=remittance_raw,
            nexus_beneficiary_upi=nexus_upi,
            nexus_platform=nexus_platform,
        )
 
    # ─── VALIDATOR ────────────────────────────────────────────
 
    def _validate(self, msg: FedNowMessage):
        """Business validation rules for NexusBridge micro-payments."""
 
        if msg.currency != "USD":
            raise CurrencyMismatchError(
                f"Expected USD, got {msg.currency}. "
                "NexusBridge only accepts USD→INR flows."
            )
 
        if msg.amount_usd < self.MIN_AMOUNT_USD:
            raise InvalidAmountError(f"Amount ${msg.amount_usd} below minimum ${self.MIN_AMOUNT_USD}")
 
        if msg.amount_usd > self.MAX_AMOUNT_USD:
            raise InvalidAmountError(
                f"Amount ${msg.amount_usd} exceeds micro-payment ceiling ${self.MAX_AMOUNT_USD}. "
                "Use SWIFT for larger transfers."
            )
 
        if not msg.nexus_beneficiary_upi:
            raise MissingFieldError(
                "Beneficiary UPI ID missing from remittance info. "
                "Expected format: NEXUS|UPI:name@bank|PLATFORM:..."
            )
 
        if "@" not in msg.nexus_beneficiary_upi:
            raise MissingFieldError(
                f"Invalid UPI ID format: {msg.nexus_beneficiary_upi!r}. "
                "Must contain @ (e.g. name@upi)"
            )
 
    # ─── MAPPER ───────────────────────────────────────────────
 
    def _map_to_upi(self, msg: FedNowMessage, inr_amount: Decimal) -> UPIPayload:
        """
        Map FedNow fields → UPI payload.
        Field mapping documented inline for audit trail.
        """
        return UPIPayload(
            # NexusBridge-generated UPI txn ID (must be unique per NPCI rules)
            txn_id=f"NXB{uuid.uuid4().hex[:20].upper()}",
 
            # Preserve FedNow end-to-end ID for cross-system reconciliation
            txn_ref_id=msg.end_to_end_id,
 
            # INR amount as string — UPI API requires string, not float
            amount=str(inr_amount),
            currency="INR",
 
            # NexusBridge's own Vostro VPA (pre-funded pool)
            payer_vpa="nexusbridge@axisbank",
 
            # Freelancer's UPI ID from remittance field
            payee_vpa=msg.nexus_beneficiary_upi,
            payee_name=msg.creditor_name,
 
            purpose="P2P",
            remarks=f"Gig payment via NexusBridge | {msg.nexus_platform}",
            mcc="0000",
 
            # Audit trail
            originating_tx_id=msg.message_id,
            platform=msg.nexus_platform,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
 
 
# ─────────────────────────────────────────────────────────────
# FEDNOW MESSAGE FACTORY  (for testing)
# ─────────────────────────────────────────────────────────────
 
def make_fednow_xml(
    amount_usd: str = "9.50",
    beneficiary_upi: str = "freelancer@upi",
    platform: str = "Upwork",
    message_id: str = None,
    end_to_end_id: str = None,
    debtor_name: str = "John Smith",
    currency: str = "USD",
) -> str:
    """
    Generate a realistic FedNow pacs.008.001.08 XML message.
    Used for testing and simulation.
    """
    msg_id = message_id or f"FEDNOW{uuid.uuid4().hex[:12].upper()}"
    e2e_id = end_to_end_id or f"E2E{uuid.uuid4().hex[:16].upper()}"
    tx_id  = f"TX{uuid.uuid4().hex[:18].upper()}"
    now    = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
 
    remittance = f"NEXUS|UPI:{beneficiary_upi}|PLATFORM:{platform}|Payment for services"
 
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:pacs.008.001.08"
          xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <FIToFICstmrCdtTrf>
    <GrpHdr>
      <MsgId>{msg_id}</MsgId>
      <CreDtTm>{now}</CreDtTm>
      <NbOfTxs>1</NbOfTxs>
      <SttlmInf>
        <SttlmMtd>CLRG</SttlmMtd>
      </SttlmInf>
    </GrpHdr>
    <CdtTrfTxInf>
      <PmtId>
        <InstrId>INSTR{msg_id}</InstrId>
        <EndToEndId>{e2e_id}</EndToEndId>
        <TxId>{tx_id}</TxId>
      </PmtId>
      <IntrBkSttlmAmt Ccy="{currency}">{amount_usd}</IntrBkSttlmAmt>
      <ChrgBr>SLEV</ChrgBr>
      <Dbtr>
        <Nm>{debtor_name}</Nm>
      </Dbtr>
      <DbtrAcct>
        <Id>
          <Othr>
            <Id>123456789</Id>
          </Othr>
        </Id>
      </DbtrAcct>
      <DbtrAgt>
        <FinInstnId>
          <ClrSysMmbId>
            <MmbId>021000021</MmbId>
          </ClrSysMmbId>
        </FinInstnId>
      </DbtrAgt>
      <Cdtr>
        <Nm>NexusBridge Nostro</Nm>
      </Cdtr>
      <CdtrAcct>
        <Id>
          <Othr>
            <Id>NEXUS_NOSTRO_USD_001</Id>
          </Othr>
        </Id>
      </CdtrAcct>
      <RmtInf>
        <Ustrd>{remittance}</Ustrd>
      </RmtInf>
    </CdtTrfTxInf>
  </FIToFICstmrCdtTrf>
</Document>"""
 