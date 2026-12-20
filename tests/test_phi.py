from src.phi import contains_phi, redact


def test_redacts_common_identifiers():
    s = ("MRN: A1234567 patient: John Smith DOB: 1961-04-02 call 416-555-0199 "
         "mail jane@hospital.org SSN 123-45-6789")
    out = redact(s)
    for leaked in ["A1234567", "John Smith", "1961-04-02", "416-555-0199",
                   "jane@hospital.org", "123-45-6789"]:
        assert leaked not in out
    assert "[REDACTED:MRN]" in out


def test_hl7_pid_segment():
    assert redact("msg PID|1||12345^^^HOSP||DOE^JANE") == "msg [REDACTED:HL7_PID]"


def test_leaves_it_data_alone():
    line = "ORA-12514 listener RISPROD on 10.20.8.21:1521"
    assert redact(line) == line
    assert not contains_phi(line)
