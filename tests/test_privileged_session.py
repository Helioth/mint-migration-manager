import io
import json
import sys
import unittest
from unittest.mock import patch

import privileged_archive


class PrivilegedSessionTests(unittest.TestCase):
    def test_session_protocol_waits_for_request_and_returns_result(self):
        request={
            "stage":"/tmp/stage","roots":["/tmp/source"],
            "archive":"/tmp/archive","warnings":"/tmp/warnings",
            "owner_uid":1000,"owner_gid":1000,"compression":"standard",
        }
        stdout=io.StringIO()
        with patch.object(sys,"argv",["privileged_archive.py","--session"]), \
             patch.object(sys,"stdin",io.StringIO(json.dumps(request)+"\n")), \
             patch.object(sys,"stdout",stdout), \
             patch.object(privileged_archive.os,"geteuid",return_value=0), \
             patch.object(privileged_archive,"create_archive",return_value={
                 "archive":"/tmp/archive","files":5,"warnings":0
             }) as create:
            privileged_archive.main()
        output=stdout.getvalue().splitlines()
        self.assertEqual(output[0],"READY")
        self.assertTrue(output[1].startswith("RESULT|"))
        self.assertEqual(json.loads(output[1][7:])["files"],5)
        create.assert_called_once_with(
            "/tmp/stage",["/tmp/source"],"/tmp/archive","/tmp/warnings",
            1000,1000,"standard"
        )

    def test_session_protocol_rejects_incomplete_request(self):
        stdout=io.StringIO()
        with patch.object(sys,"argv",["privileged_archive.py","--session"]), \
             patch.object(sys,"stdin",io.StringIO(json.dumps({"stage":"/tmp/stage"})+"\n")), \
             patch.object(sys,"stdout",stdout), \
             patch.object(privileged_archive.os,"geteuid",return_value=0):
            with self.assertRaisesRegex(RuntimeError,"[Ii]ncomplete"):
                privileged_archive.main()
        self.assertEqual(stdout.getvalue().strip(),"READY")


if __name__=="__main__":
    unittest.main()
