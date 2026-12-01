import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from closedloop.core import Loop, LoopError, now
from closedloop.service import create_app


class ConsoleTests(unittest.TestCase):
    def test_assigned_evidence_abstention_and_scoped_media(self):
        with tempfile.TemporaryDirectory() as root:
            loop=Loop(root)
            try:
                video=b"\x00\x00\x00\x14ftypmp42"+b"fixture"
                key=hashlib.sha256(video).hexdigest()
                media=Path(root)/"media"
                media.mkdir()
                (media/key).write_bytes(video)
                sid=loop.ingest({"event_id":"media","source":"test","group_id":"g",
                                 "event_time":now(),"features":[1,2],"media_sha256":key})
                loop.work()
                loop.assign_annotation(sid,1,["a","b"],"r")
                app=create_app(root,{"operator":"o"*32,"auditor":"d"*32},
                    {name:{"role":role,"token":token*32} for name,role,token in
                     (("a","annotator","a"),("b","annotator","b"),("r","reviewer","r"),("other","annotator","x"))}, True)

                def request(method,path,token="",body=None):
                    payload=json.dumps(body).encode() if body is not None else b""
                    status=[]
                    result=app({"REQUEST_METHOD":method,"PATH_INFO":path,"HTTP_AUTHORIZATION":"Bearer "+token,
                                "CONTENT_TYPE":"application/json","CONTENT_LENGTH":str(len(payload)),
                                "wsgi.input":io.BytesIO(payload)},lambda code,headers:status.append((code,dict(headers))))
                    return status[0],b"".join(result)

                (code,headers),content=request("GET","/console")
                self.assertTrue(code.startswith("200"))
                self.assertIn(b"Data Infra",content)
                self.assertIn("Content-Security-Policy",headers)
                self.assertTrue(request("GET","/readyz")[0][0].startswith("200"))
                base={"sample_id":sid,"revision":1}
                self.assertTrue(request("POST","/v1/annotations/detail","x"*32,base)[0][0].startswith("400"))
                _,content=request("POST","/v1/annotations/media","a"*32,base)
                self.assertEqual(content,video)
                _,content=request("POST","/v1/annotations/detail","a"*32,base)
                self.assertNotIn("votes",json.loads(content))
                self.assertTrue(request("POST","/v1/annotations/vote","a"*32,dict(base,label=None,reason="blur",confidence=.2))[0][0].startswith("200"))
                self.assertTrue(request("POST","/v1/annotations/vote","b"*32,dict(base,label=1))[0][0].startswith("200"))
                _,content=request("POST","/v1/annotations/review-detail","r"*32,base)
                self.assertEqual(json.loads(content)["votes"][0]["reason"],"blur")
                self.assertTrue(request("POST","/v1/annotations/review","r"*32,dict(base,unresolved=True,reason="cannot verify"))[0][0].startswith("200"))
                self.assertEqual(loop.annotation_tasks("r","reviewer"),[])
                with self.assertRaises(LoopError):
                    loop.publish("invalid",[{"sample_id":sid,"split":"train"}])
                self.assertTrue(request("POST","/v1/reports/holdout","o"*32,{"run_id":"x"})[0][0].startswith("401"))
                _,content=request("GET","/metrics","o"*32)
                self.assertIn(b'closedloop_jobs{state="succeeded"} 1',content)
            finally:
                loop.close()
