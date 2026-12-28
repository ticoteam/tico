// A fake clock for request deadlines in a Node child process, loaded with `node --import <this file>`.
// AbortSignal.timeout(ms) gives a signal that aborts only when the test moves this clock past it, never on the wall
// clock. The test moves it by writing a whole number of milliseconds and a newline to the pipe whose descriptor is in
// TICO_FAKE_CLOCK_FD. Every other timer stays real.
import net from 'node:net';

let now = 0;
let due = [];

AbortSignal.timeout = ms => {
  const control = new AbortController();
  due.push({ at: now + ms, control });
  return control.signal;
};

const pipe = new net.Socket({ fd: Number(process.env.TICO_FAKE_CLOCK_FD), readable: true, writable: false });
pipe.unref();
let text = '';
pipe.setEncoding('utf8');
pipe.on('data', chunk => {
  text += chunk;
  const lines = text.split('\n');
  text = lines.pop();
  for (const line of lines) {
    now += Number(line);
    const fire = due.filter(d => d.at <= now);
    due = due.filter(d => d.at > now);
    for (const d of fire) d.control.abort(new DOMException('The operation was aborted due to timeout', 'TimeoutError'));
  }
});
