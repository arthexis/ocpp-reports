import pytest
from ocpp_reports import diagnostic_client as client

CONFIG=("site-a","synthetic-secret","https://collector.example")


def test_identity_and_source_bound_helper(monkeypatch):
    calls=[]
    def exchange(config,method,path,payload=None):
        calls.append((method,path,payload))
        return {"state":"pending"}
    monkeypatch.setattr(client,"exchange",exchange)
    identity=client.perform({"operation":"identity"},CONFIG)
    assert identity=={"source_id":CONFIG[0],"origin":CONFIG[2]}
    request={"operation":"reserve","source_id":"site-a","origin":CONFIG[2],"request_id":"a"*32,"cp":"CP1"}
    assert client.perform(request,CONFIG)["response"]=={"state":"pending"}
    assert len(calls)==1
    for key,value in (("source_id","site-b"),("origin","https://other.example"),("request_id","../bad"),("cp","../bad")):
        with pytest.raises(ValueError):
            client.perform({**request,key:value},CONFIG)
    assert len(calls)==1
    assert CONFIG[1] not in str(identity)
