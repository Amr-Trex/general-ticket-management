"""Unit tests for Pakistani bank credit email parsing and fuzzy name matching."""

from __future__ import annotations

from app.parsers import (
    names_are_similar,
    normalize_name,
    normalize_ref_id,
    parse_bank_credit_email,
)


def test_parse_meezan_credit_email() -> None:
    subject = "Meezan Bank - Credit Alert"
    body = (
        "Dear Customer, Your Meezan Bank Account ****1234 has been credited with "
        "PKR 1,500.00 from MUHAMMAD AHMED RAZA via Raast on 28-Nov-2026. "
        "TID: 987654321012."
    )
    parsed = parse_bank_credit_email(subject, body)
    assert parsed is not None
    assert parsed.bank_template == "meezan"
    assert parsed.amount == 1500.00
    assert parsed.ref_id == "987654321012"
    assert parsed.sender_name == "MUHAMMAD AHMED RAZA"


def test_parse_bank_alfalah_credit_email() -> None:
    subject = "Bank Alfalah Transaction Alert"
    body = (
        "Dear Customer, PKR 2,500.00 has been credited to your Account **5678. "
        "Sender Name: FATIMA ZAHRA | Sender Bank: HBL | RRN: 633211998877 | Date: 28-11-2026."
    )
    parsed = parse_bank_credit_email(subject, body)
    assert parsed is not None
    assert parsed.bank_template == "alfalah"
    assert parsed.amount == 2500.00
    assert parsed.ref_id == "633211998877"
    assert parsed.sender_name == "FATIMA ZAHRA"


def test_parse_hbl_credit_email() -> None:
    subject = "HBL Account Credit Notification"
    body = (
        "Your HBL account ending 9012 is credited with Rs. 1500 on 28/11/2026 14:30. "
        "From: ALI HASSAN. Trx ID: HBL99283746. Available balance is Rs. 45,000.00."
    )
    parsed = parse_bank_credit_email(subject, body)
    assert parsed is not None
    assert parsed.bank_template == "hbl"
    assert parsed.amount == 1500.00
    assert parsed.ref_id == "HBL99283746"
    assert parsed.sender_name == "ALI HASSAN"


def test_parse_sadapay_credit_email() -> None:
    subject = "Money received! - SadaPay"
    body = (
        "You just received Rs 1,500 from ZAINAB BATOOL (NayaPay) via Raast. "
        "Reference: SP-44556677."
    )
    parsed = parse_bank_credit_email(subject, body)
    assert parsed is not None
    assert parsed.bank_template == "sadapay"
    assert parsed.amount == 1500.00
    assert parsed.ref_id == "SP-44556677"
    assert parsed.sender_name == "ZAINAB BATOOL"


def test_parse_abl_credit_email() -> None:
    subject = "Transaction Alert - Allied Bank Limited"
    body = (
        "Dear ABC,\n\n"
        "PKR 500.00 has been received in your Account No: ***00XX on Wednesday, "
        "25-Nov-2026 at 06:29 PM.\n\n"
        "Transaction details are as follow:\n\n"
        "Transaction Description :\tRAAST Transfer\n"
        "Sender Name :\tAhmed Ali\n"
        "Sender Account :\t***XXXX\n"
        "Transaction Reference :\t777777\n\n"
        "If you need any assistance, please contact our 24/7 Allied Phone Banking on "
        "042-111225225 or send Hi to 0300 1225 225 for free WhatsApp Banking.\n\n"
        "Yours sincerely,\n"
        "Allied Bank Limited"
    )
    parsed = parse_bank_credit_email(subject, body)
    assert parsed is not None
    assert parsed.bank_template == "abl"
    assert parsed.amount == 500.00
    assert parsed.ref_id == "777777"
    assert parsed.sender_name == "AHMED ALI"


def test_reject_abl_debit_email() -> None:
    parsed = parse_bank_credit_email(
        "Transaction Alert - Allied Bank Limited",
        (
            "Dear ABC,\n\n"
            "PKR 500.00 has been debited from your Account No: ***00XX on Wednesday, "
            "25-Nov-2026 at 06:29 PM.\n\n"
            "Yours sincerely,\n"
            "Allied Bank Limited"
        ),
    )
    assert parsed is None


def test_parse_html_table_bank_email_and_missing_ref() -> None:
    subject = "Raast Credit Alert"
    html = """
    <html>
      <body>
        <script>var ignore = "PKR 99999";</script>
        <p>Funds received in your account.</p>
        <table>
          <tr><td>Amount</td><td>PKR 3,250.50</td></tr>
          <tr><td>Sender Name</td><td>Mr. Usman Tariq</td></tr>
          <tr><td>Reference Number</td><td>N/A</td></tr>
        </table>
      </body>
    </html>
    """
    parsed = parse_bank_credit_email(subject, html)
    assert parsed is not None
    assert parsed.amount == 3250.50
    assert parsed.sender_name == "USMAN TARIQ"
    assert parsed.ref_id is None
    assert "ignore" not in parsed.raw_snippet


def test_reject_outgoing_debit_and_promotional_emails() -> None:
    debit_1 = parse_bank_credit_email(
        "Meezan Debit Alert",
        "Your account ****1234 has been debited by PKR 1,500.00 on 28-Nov-2026.",
    )
    debit_2 = parse_bank_credit_email(
        "SadaPay Transfer",
        "You sent Rs. 1,500 to Ali Khan via Raast.",
    )
    debit_3 = parse_bank_credit_email(
        "Payment Confirmation",
        "PKR 2,000 paid to ABC Store. Ref: 123456.",
    )
    promo = parse_bank_credit_email(
        "Weekend Cashback Offer",
        "Spend PKR 10,000 with your card and enjoy discounts!",
    )
    assert debit_1 is None
    assert debit_2 is None
    assert debit_3 is None
    assert promo is None


def test_accept_mixed_wording_when_clearly_credited() -> None:
    parsed = parse_bank_credit_email(
        "Credit Alert",
        "PKR 1,500.00 debited from sender account and credited to your account "
        "from HAMZA SHAIKH. TID: 55667788.",
    )
    assert parsed is not None
    assert parsed.amount == 1500.00
    assert parsed.ref_id == "55667788"
    assert parsed.sender_name == "HAMZA SHAIKH"


def test_raw_snippet_truncated_to_400_chars() -> None:
    long_filler = "DETAILS " * 100
    parsed = parse_bank_credit_email(
        "Credit Alert",
        f"Your account has been credited with PKR 1,500.00 from BILAL AHMED. {long_filler}",
    )
    assert parsed is not None
    assert len(parsed.raw_snippet) <= 400


def test_normalize_and_fuzzy_name_matching() -> None:
    assert normalize_name("  Mr. Muhammad   Ali-Khan ") == "MUHAMMAD ALI KHAN"
    assert normalize_ref_id("tid: sp-12345 ") == "SP-12345"
    assert normalize_ref_id("N/A") is None

    assert names_are_similar("BILAL KHAN", "MUHAMMAD BILAL KHAN") is True
    assert names_are_similar("MUHAMMAD AHMED", "MUHAMMAD AHMAD") is True
    assert names_are_similar("MUHAMMAD ABDUR REHM", "MUHAMMAD ABDUR REHMAN") is True
    assert names_are_similar("ALI", "KHALID") is False
    assert names_are_similar("FATIMA ZAHRA", "ZAINAB BATOOL") is False


def test_blank_fields_do_not_bleed_across_newlines_and_reject_debit_ack() -> None:
    parsed_blank = parse_bank_credit_email(
        "Transaction Alert - Allied Bank Limited",
        (
            "PKR 500.00 has been received in your Account No: ***00XX.\n"
            "Sender Name :\n"
            "Transaction Reference :\n"
            "Please contact our helpline."
        ),
    )
    assert parsed_blank is not None
    assert parsed_blank.amount == 500.00
    assert parsed_blank.sender_name == ""
    assert parsed_blank.ref_id is None

    debit_ack = parse_bank_credit_email(
        "Transfer Request",
        "Your transfer to Ahmed Ali of PKR 500.00 has been received for processing.",
    )
    assert debit_ack is None


def test_parse_abl_html_with_nbsp_and_nested_blocks() -> None:
    html = """
    <html><body>
      <p>Dear MUHAMMAD UMAIS,</p>
      <p>PKR&nbsp;10.00&nbsp;has&nbsp;been&nbsp;received in your Account No: ***0016 on Monday , 30-Nov-2026 at 11:53 PM.</p>
      <table>
        <tr><td><p>Transaction&nbsp;Description&nbsp;:</p></td><td><p>RAAST Transfer</p></td></tr>
        <tr><td><p>Sender&nbsp;Name&nbsp;:</p></td><td><p>Rai Sardar Ahmed</p></td></tr>
        <tr><td><p>Sender&nbsp;Account&nbsp;:</p></td><td><p>***6114</p></td></tr>
        <tr><td><p>Transaction&nbsp;Reference&nbsp;:</p></td><td><p>225187</p></td></tr>
      </table>
      <div>If you need any assistance, please contact Allied Bank Limited.</div>
    </body></html>
    """
    parsed = parse_bank_credit_email("Credit Alert", html)
    assert parsed is not None
    assert parsed.bank_template == "abl"
    assert parsed.amount == 10.00
    assert parsed.sender_name == "RAI SARDAR AHMED"
    assert parsed.ref_id == "225187"

    stacked_divs = """
    <div>Dear MUHAMMAD UMAIS,</div>
    <div>PKR 500.00 has been received in your Account No: ***0016.</div>
    <div>Sender Name :</div><div>Muhammad Umais</div>
    <div>Transaction Reference :</div><div>797759</div>
    <div>Yours sincerely, Allied Bank Limited</div>
    """
    parsed_stacked = parse_bank_credit_email("Credit Alert", stacked_divs)
    assert parsed_stacked is not None
    assert parsed_stacked.bank_template == "abl"
    assert parsed_stacked.amount == 500.00
    assert parsed_stacked.sender_name == "MUHAMMAD UMAIS"
    assert parsed_stacked.ref_id == "797759"

    single_line = (
        "Dear MUHAMMAD UMAIS, PKR 10.00 has been received in your Account No: ***0016 "
        "on Monday , 30-Nov-2026 at 11:53 PM. Transaction details are as follow: "
        "Transaction Description : RAAST Transfer Sender Name : Muhammad Umais "
        "Sender Account : ***6114 Transaction Reference : 225187 "
        "If you need any assistance, please contact Allied Bank Limited."
    )
    parsed_single = parse_bank_credit_email("Credit Alert", single_line)
    assert parsed_single is not None
    assert parsed_single.bank_template == "abl"
    assert parsed_single.amount == 10.00
    assert parsed_single.sender_name == "MUHAMMAD UMAIS"
    assert parsed_single.ref_id == "225187"
