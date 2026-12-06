"""Immutable feature contracts and durable per-attempt quality evidence."""
import json
import math
import os
import re

from .core import LoopError, digest, encode, feature_schema, features, now


SHA256 = re.compile(r"^[0-9a-f]{64}$")


def bounded_text(value, field):
    if not isinstance(value,str) or not value.strip() or len(value)>160:
        raise LoopError("Invalid contract " + field)
    return value


def normalize(definition):
    if not isinstance(definition,dict) or set(definition)-{
            "schema","producer","config_sha256","features","required_fields","require_media"}:
        raise LoopError("Unknown feature contract fields")
    name=bounded_text(definition.get("schema"),"schema")
    producer=bounded_text(definition.get("producer"),"producer")
    specifications=definition.get("features")
    if not isinstance(specifications,list) or not 1<=len(specifications)<=4096:
        raise LoopError("A contract needs 1–4096 ordered feature definitions")
    normalized=[]
    names=set()
    for item in specifications:
        if not isinstance(item,dict) or set(item)-{"name","unit","min","max","on_violation"}:
            raise LoopError("Unknown feature definition fields")
        field=bounded_text(item.get("name"),"feature name")
        if field in names:
            raise LoopError("Feature names must be unique")
        names.add(field)
        severity=item.get("on_violation","error")
        if severity not in ("error","warning"):
            raise LoopError("Range violations must be error or warning")
        result={"name":field,"unit":bounded_text(item.get("unit","unitless"),"unit"),
                "on_violation":severity}
        for bound in ("min","max"):
            if bound in item:
                value=item[bound]
                if not isinstance(value,(int,float)) or isinstance(value,bool):
                    raise LoopError("Feature bounds must be finite numbers")
                try:
                    if not math.isfinite(value):
                        raise LoopError("Feature bounds must be finite numbers")
                    result[bound]=float(value)
                except OverflowError as exc:
                    raise LoopError("Feature bounds exceed floating-point range") from exc
        if "min" in result and "max" in result and result["min"]>result["max"]:
            raise LoopError("Feature minimum exceeds maximum")
        normalized.append(result)
    fields=definition.get("required_fields",[])
    if not isinstance(fields,list) or len(fields)>64 or any(not isinstance(f,str) or not f.strip() or len(f)>160 for f in fields):
        raise LoopError("Invalid required metadata fields")
    if len(set(fields))!=len(fields) or type(definition.get("require_media",False)) is not bool:
        raise LoopError("Invalid contract metadata rules")
    result={"schema":name,"producer":producer,"features":normalized,
            "required_fields":sorted(fields),"require_media":definition.get("require_media",False)}
    if "config_sha256" in definition:
        value=definition["config_sha256"]
        if not isinstance(value,str) or not SHA256.fullmatch(value):
            raise LoopError("Invalid producer configuration digest")
        result["config_sha256"]=value
    return result


def get(loop, name, required=True):
    bounded_text(name,"schema")
    row=loop.db.execute("SELECT * FROM feature_contracts WHERE name=?",(name,)).fetchone()
    if not row:
        if required:
            raise LoopError("Feature contract is not registered: "+str(name))
        return None
    return decode_registered(name, row)


def decode_registered(name, row):
    definition=json.loads(row["definition"])
    if digest(row["definition"].encode())!=row["sha256"] or definition.get("schema")!=name:
        raise LoopError("Feature contract integrity check failed")
    return {"schema":name,"sha256":row["sha256"],"definition":definition,"created":row["created"]}


def register(loop, definition):
    definition=normalize(definition)
    name=definition["schema"]
    raw=encode(definition)
    key=digest(raw.encode())
    with loop.transaction():
        previous=get(loop,name,False)
        if previous:
            if previous["sha256"]!=key:
                raise LoopError("Feature contract is immutable; register a new schema version")
            return previous
        if loop.db.execute("SELECT 1 FROM sample_policies WHERE feature_schema=? LIMIT 1",(name,)).fetchone():
            raise LoopError("Schema already has uncontracted samples; choose a new version")
        legacy=loop.db.execute("SELECT e.payload FROM events e JOIN samples s ON s.event_id=e.id "
                               "LEFT JOIN sample_policies p ON p.sample_id=s.id WHERE p.sample_id IS NULL")
        if any(feature_schema(json.loads(row["payload"]))==name for row in legacy):
            raise LoopError("Schema already has legacy samples; choose a new version")
        loop.db.execute("INSERT INTO feature_contracts VALUES(?,?,?,?)",(name,key,raw,now()))
        loop.audit("feature_contract_registered",name,{"contract_sha256":key})
        return get(loop,name)


def require_registration(loop, name):
    if os.getenv("CLOSEDLOOP_REQUIRE_CONTRACT")=="1":
        get(loop,name)


def inspect(loop, sample):
    event_row=loop.row("events",sample["event_id"])
    event=json.loads(event_row["payload"])
    name=feature_schema(event)
    contract=get(loop,name,False)
    errors, warnings = [], []

    def issue(target, code, field=None):
        target.append(dict(code=code,**({"field":field} if field is not None else {})))

    if digest(event_row["payload"].encode())!=event_row["digest"]:
        issue(errors,"event_digest_mismatch")
    vector=None
    try:
        vector=features(loop.get(sample["object_hash"])["features"])
    except (LoopError,KeyError,TypeError,ValueError,OverflowError):
        issue(errors,"invalid_or_missing_features")
    if contract:
        definition=contract["definition"]
        if vector is not None:
            if len(vector)!=len(definition["features"]):
                issue(errors,"dimension_mismatch")
            else:
                for feature,value in zip(definition["features"],vector):
                    if value<feature.get("min",-math.inf) or value>feature.get("max",math.inf):
                        issue(errors if feature["on_violation"]=="error" else warnings,
                              "out_of_range",feature["name"])
        for field in definition["required_fields"]:
            value=event.get(field)
            if value is None or isinstance(value,str) and not value.strip():
                issue(errors,"missing_metadata",field)
        media=event.get("media_sha256")
        if definition["require_media"] or media is not None:
            if not isinstance(media,str) or not SHA256.fullmatch(media):
                issue(errors,"invalid_media_reference")
            else:
                from .maintenance import verify_media
                try:
                    verify_media(loop,media)
                except (LoopError,FileNotFoundError):
                    issue(errors,"missing_or_corrupt_media")
    return {"sample_id":sample["id"],"event_sha256":event_row["digest"],"object_sha256":sample["object_hash"],
            "feature_schema":name,"contract_sha256":contract["sha256"] if contract else None,
            "dimension":len(vector) if vector is not None else None,"errors":errors,"warnings":warnings,
            "outcome":"QUARANTINED" if errors else "READY"}


def record(loop, job, report):
    raw=encode(report)
    key=digest(raw.encode())
    loop.db.execute("INSERT INTO quality_checks VALUES(?,?,?,?,?,?,?)",
                    (job["sample_id"],job["attempts"],report["contract_sha256"],report["outcome"],key,raw,now()))
    return key


def read_report(row):
    report=json.loads(row["report"])
    if (digest(row["report"].encode())!=row["report_sha256"] or
            report.get("sample_id")!=row["sample_id"] or report.get("outcome")!=row["outcome"]
            or report.get("contract_sha256")!=row["contract_sha256"]):
        raise LoopError("Quality report integrity check failed")
    return dict(report,attempt=row["attempt"],report_sha256=row["report_sha256"],created=row["created"])


def history(loop, sample_id):
    sample=loop.row("samples",sample_id)
    rows=loop.db.execute("SELECT * FROM quality_checks WHERE sample_id=? ORDER BY attempt DESC LIMIT 20",(sample_id,))
    return {"sample_id":sample_id,"status":sample["status"],"checks":[read_report(row) for row in rows]}


def quarantined(loop):
    rows=loop.db.execute("SELECT id AS sample_id,source,event_time,error FROM samples "
                         "WHERE status='QUARANTINED' ORDER BY event_time DESC,id LIMIT 100")
    return [dict(row) for row in rows]


def evidence(loop, sample_id, contract, attempt=None):
    if attempt is None:
        job=loop.db.execute("SELECT attempts FROM jobs WHERE sample_id=?",(sample_id,)).fetchone()
        if not job:
            raise LoopError("Sample has no quality job")
        attempt=job["attempts"]
    row=loop.db.execute("SELECT q.*,s.object_hash AS expected_object,e.digest AS expected_event FROM quality_checks q "
                        "JOIN samples s ON s.id=q.sample_id JOIN events e ON e.id=s.event_id "
                        "WHERE q.sample_id=? AND q.attempt=?",(sample_id,attempt)).fetchone()
    if not row:
        raise LoopError("Contracted sample has no quality evidence")
    report=read_report(row)
    if (report["event_sha256"]!=row["expected_event"] or report["object_sha256"]!=row["expected_object"]
            or report["contract_sha256"]!=contract["sha256"] or report["feature_schema"]!=contract["schema"]
            or report["outcome"]!="READY" or report["errors"] or report["dimension"]!=len(contract["definition"]["features"])):
        raise LoopError("Sample did not pass its registered contract")
    return report


def release_contract(loop,manifest):
    contract=get(loop,manifest["feature_schema"],False) if manifest.get("feature_schema") else None
    quality=manifest.get("quality")
    if bool(quality)!=bool(contract) or (contract and quality.get("contract_sha256")!=contract["sha256"]):
        raise LoopError("Release contract binding differs")
    return contract


def member_evidence(loop,member,contract):
    if "quality_attempt" not in member or "quality_report_sha256" not in member:
        raise LoopError("Release member does not pin quality evidence")
    report=evidence(loop,member["sample_id"],contract,member["quality_attempt"])
    if report["report_sha256"]!=member["quality_report_sha256"] or report["object_sha256"]!=member["object_hash"]:
        raise LoopError("Release quality evidence differs")
    return report
