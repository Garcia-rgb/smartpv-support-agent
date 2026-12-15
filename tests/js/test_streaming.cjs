const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const html = fs.readFileSync(path.join(__dirname, '../../static/index.html'), 'utf8');
const source = html.slice(html.indexOf('async function readInputStream('), html.indexOf('function showLogin('));
const read = vm.runInNewContext(source + ';readInputStream', { TextDecoder });

function response(text) {
  const bytes = Buffer.from(text, 'utf8');
  return { body: new ReadableStream({
    start(controller) {
      for (let i = 0; i < bytes.length; i += 2) controller.enqueue(bytes.subarray(i, i + 2));
      controller.close();
    },
  }) };
}

test('parses split UTF-8 SSE frames and waits for the committed result', async () => {
  const stages = [];
  const result = await read(response(
    ': ping\n\nevent: token\ndata: {"delta":"数采"}\n\n' +
    'event: done\ndata: {"answer":"数采 E"}\n\n',
  ), (type, data) => stages.push([type, data.delta]));
  assert.deepEqual(stages, [['token', '数采']]);
  assert.equal(result.answer, '数采 E');
});

test('treats truncated streams as failures and preserves route-error status', async () => {
  await assert.rejects(read(response(': ping\n\n'), () => {}), /连接中断/);
  await assert.rejects(read(response(
    'event: error\ndata: {"status":404,"detail":"会话不存在"}\n\n',
  ), () => {}), error => error.status === 404 && error.streamError === true);
});
