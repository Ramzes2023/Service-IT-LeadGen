"""Visibility-only B2B audit must not expand the production polling path."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "integrations/apps_script/Code.gs"

JS = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const ids = ['0000000000000001','0000000000000002','0000000000000003','0000000000000004'];
const lists = [];
const reads = [];
const logs = [];
const writes = [];
const fail = process.argv[2] === 'mismatch';
const properties = {
  SERVICEIT_SOURCE_4677923: 'DISPATCHED:opaque-receipt',
  ['SERVICEIT_EMAIL_' + ids[0]]: 'DONE',
  ['SERVICEIT_EMAIL_' + ids[1]]: 'REVIEW_REQUIRED',
};
const labels = {
  [ids[0]]: ['TRASH'],
  [ids[1]]: ['SPAM'],
  [ids[2]]: ['INBOX'],
};
function deny(...args) { writes.push(args); throw Error('WRITE_FORBIDDEN'); }
const ctx = {
  console: {log: value => logs.push(value)},
  UrlFetchApp: {fetch: deny},
  Gmail: {Users: {Messages: {
    list: (user, options) => {
      assert.strictEqual(user, 'me');
      lists.push(options);
      if (options.includeSpamTrash === false) return {messages: []};
      assert.strictEqual(options.includeSpamTrash, true);
      assert.strictEqual(options.maxResults, 10);
      assert.ok(options.q.startsWith('from:marketplace@b2b-center.ru newer_than:60d "'));
      if (options.q.endsWith('"4674919"')) return {
        messages: [...ids, ids[0]].map(id => ({id})), nextPageToken: 'more'
      };
      if (options.q.endsWith('"4710563"')) return {messages: [{id: ids[1]}]};
      return {messages: []};
    },
    get: (user, id, options) => {
      assert.strictEqual(user, 'me');
      assert.strictEqual(options.format, 'minimal');
      assert.strictEqual(options.fields, 'id,labelIds');
      reads.push(id);
      return {id: fail ? 'different' : id, labelIds: labels[id]};
    },
    modify: deny,
    trash: deny
  }}}
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
ctx.privateConfig_ = () => ({});
ctx.assertMailbox_ = () => true;
ctx.scriptProperties_ = () => ({
  getProperty: key => properties[key] || null,
  setProperty: deny,
  deleteProperty: deny,
  deleteAllProperties: deny
});
if (fail) {
  assert.throws(() => ctx.serviceITB2BExactDeliveryAuditReadOnly(), /READBACK_ID_MISMATCH/);
  assert.strictEqual(writes.length, 0);
  assert.strictEqual(logs.length, 0);
  process.stdout.write(JSON.stringify({blocked: true}));
} else {
  ctx.listVendorMessageIds_();
  assert.strictEqual(lists[0].includeSpamTrash, false);
  assert.ok(lists[0].q.includes('-in:spam -in:trash'));
  const result = ctx.serviceITB2BExactDeliveryAuditReadOnly();
  assert.strictEqual(writes.length, 0);
  assert.strictEqual(logs.length, 1);
  assert.strictEqual(reads.length, 5);
  for (const id of ids) assert.ok(!logs[0].includes(id));
  assert.ok(!logs[0].includes('opaque-receipt'));
  process.stdout.write(JSON.stringify({result, list_count: lists.length}));
}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
@pytest.mark.parametrize("mode", ["normal", "mismatch"])
def test_delivery_visibility_is_readonly(mode):
    run = subprocess.run(
        ["node", "-e", JS, str(SCRIPT), mode],
        capture_output=True, text=True, timeout=15, check=True,
    )
    output = json.loads(run.stdout)
    if mode == "mismatch":
        assert output == {"blocked": True}
        return
    result = output["result"]
    assert output["list_count"] == 8
    assert result["vps_posts"] == result["crm_writes"] == result["source_properties_modified"] == 0
    rows = {row["tender_id"]: row for row in result["tenders"]}
    assert set(rows) == {"4677923", "4677837", "4674919", "4679263",
                         "4710563", "4710482", "4710451"}
    assert rows["4677923"]["source_status"] == "DISPATCHED"
    assert rows["4674919"]["source_status"] == "NO_SOURCE_RECEIPT"
    assert rows["4674919"]["vendor_emails"] == 4
    assert rows["4674919"]["email_search"] == "MORE_THAN_10_REVIEW"
    assert rows["4674919"]["mailbox_locations"] == {
        "VISIBLE": 1, "SPAM": 1, "TRASH": 1, "UNKNOWN": 1
    }
    assert rows["4674919"]["email_states"] == {
        "DONE": 1, "REVIEW_REQUIRED": 1, "UNPROCESSED": 2
    }
    assert rows["4710563"]["mailbox_locations"]["SPAM"] == 1
