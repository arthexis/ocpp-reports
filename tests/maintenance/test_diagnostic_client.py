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

def test_lab_helper_explicit_fixed_scope(monkeypatch, capsys):
    import io,json,sys
    calls=[]
    monkeypatch.setattr(client,"lab_settings",lambda:((client.LAB_SOURCE,"synthetic-token","https://127.0.0.1:49153"),"anchor"))
    monkeypatch.setattr(client,"settings",lambda:pytest.fail("no production fallback"))
    def exchange(config,method,path,payload=None,*,context=None):
        calls.append((method,path,context))
        return {"cp":client.LAB_CP,"state":"pending"}
    monkeypatch.setattr(client,"exchange",exchange)
    def invoke(message):
        monkeypatch.setattr(sys,"stdin",io.TextIOWrapper(io.BytesIO(json.dumps(message).encode())))
        return client.run()
    assert invoke({"lab":True,"operation":"identity"})==0
    assert json.loads(capsys.readouterr().out)["source_id"]==client.LAB_SOURCE
    request={"lab":True,"operation":"reserve","source_id":client.LAB_SOURCE,
             "origin":"https://127.0.0.1:49153","request_id":"a"*32,"cp":client.LAB_CP}
    assert invoke(request)==0
    assert calls==[("POST","/api/diagnostics/requests","anchor")]
    for changed in ({"cp":"other"},{"lab":False},{"origin":"https://other.test"},{"operation":"revoke"}):
        assert invoke({**request,**changed})==1
    assert len(calls)==1
