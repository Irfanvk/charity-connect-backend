"""A member asks to change their saved date of birth: the request goes to the admins, one at a
time; approval saves it (logged with old and new date); after a rejection the member must
contact the committee."""
import json
from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.models import AuditLog, Member, RequestType, User, UserRole
from app.services.request_service import RequestService


@pytest.fixture()
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    adm = User(username="adm", password_hash="x", role=UserRole.ADMIN, full_name="Ad Min", is_active=True)
    mem = User(username="mem", password_hash="x", role=UserRole.MEMBER, full_name="Mem Ber", is_active=True)
    db.add_all([adm, mem])
    db.flush()
    member = Member(user_id=mem.id, member_code="MEM-0007", full_name="Mem Ber", monthly_amount=500,
                    status="active", date_of_birth=date(1987, 6, 14))
    db.add(member)
    db.commit()
    yield {"db": db, "member": member,
           "mem": {"user_id": mem.id, "role": "member"}, "adm": {"user_id": adm.id, "role": "admin"}}
    db.close()


def ask(env, dob, why="Typed wrongly"):
    return RequestService.create_request(env["db"], env["mem"], RequestType.PROFILE_UPDATE,
                                         "Date of birth change request", why, None, {"date_of_birth": dob})


def status_of(e):
    with pytest.raises(HTTPException) as err:
        e()
    return err.value.status_code


def test_approved_change_is_saved_and_logged(env):
    req = ask(env, "1988-06-14")
    assert json.loads(req["requested_changes"]) == {"date_of_birth": "1988-06-14"}
    assert env["member"].date_of_birth == date(1987, 6, 14)  # nothing changes before approval
    RequestService.approve_request(env["db"], env["adm"], req["id"])
    env["db"].refresh(env["member"])
    assert env["member"].date_of_birth == date(1988, 6, 14)
    log = env["db"].query(AuditLog).filter(AuditLog.action == "member_dob_change").one()
    assert "1987-06-14" in log.old_values and "1988-06-14" in log.new_values and "Typed wrongly" in log.new_values


def test_one_waiting_request_at_a_time_and_dates_checked(env):
    assert status_of(lambda: ask(env, "2030-01-01")) == 400
    assert status_of(lambda: ask(env, "1987-06-14")) == 400  # same as saved
    ask(env, "1988-06-14")
    assert status_of(lambda: ask(env, "1989-06-14")) == 409


def test_after_rejection_member_contacts_committee(env):
    req = ask(env, "1988-06-14")
    RequestService.reject_request(env["db"], env["adm"], req["id"], "Does not match the passport copy")
    env["db"].refresh(env["member"])
    assert env["member"].date_of_birth == date(1987, 6, 14)
    with pytest.raises(HTTPException) as err:
        ask(env, "1989-06-14")
    assert err.value.status_code == 403 and "contact the committee" in err.value.detail


def test_birth_date_sent_on_its_own_and_other_fields_unaffected(env):
    req = RequestService.create_request(env["db"], env["mem"], RequestType.PROFILE_UPDATE,
                                        "Address", "", None, {"address": "New flat"})
    assert json.loads(req["requested_changes"]) == {"address": "New flat"}
    assert status_of(lambda: RequestService.create_request(
        env["db"], env["mem"], RequestType.PROFILE_UPDATE, "x", "", None,
        {"date_of_birth": "1988-06-14", "address": "y"})) == 400
