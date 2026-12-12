import {createServer, type Socket, type Server} from 'node:net';
import type {ExtensionAPI} from '@oh-my-pi/pi-coding-agent';
import {chmodSync} from 'node:fs';

// Loaded explicitly by the operator. Never reopen or write omp's transcript ourselves.
export default function relay(pi: ExtensionAPI) {
  const path = process.env.TGX_LIVE_SOCKET, id = process.env.TGX_LIVE_SESSION;
  if (!path || !id) return;
  let pending: {socket: Socket, marker:string, active:boolean} | undefined;
  let server: Server | undefined;
  pi.on('session_start', (_event, ctx) => {
    if (ctx.sessionManager.getSessionId() !== id || server) return;
    server = createServer(socket => {
      socket.on('error', () => {});
      socket.setTimeout(605000, () => socket.destroy());
      let input = '';
      socket.setEncoding('utf8');
      socket.on('data', chunk => {
        input += chunk;
        if (input.length > 65536) return socket.destroy();
        if (!input.includes('\n')) return;
        socket.pause();
        try {
          const request = JSON.parse(input);
          if (request.session !== id || ctx.sessionManager.getSessionId() !== id) return socket.destroy();
          if (request.ping) return socket.end('online');
          if (pending || !ctx.isIdle()) return socket.end(JSON.stringify({answer:'Терминал занят. Повторите запрос после ответа.'})+'\n');
          if (typeof request.text !== 'string' || !/^[a-f0-9]{16}$/.test(request.tag)) return socket.destroy();
          const marker = `[Telegram ${request.tag}]`;
          pending = {socket, marker, active:false};
          socket.once('close', () => { if (pending?.socket === socket) pending = undefined; });
          Promise.resolve(pi.sendUserMessage(`${marker} ${request.text}`)).catch(() => socket.destroy());
        } catch { socket.destroy(); }
      });
    });
    server.on('error', () => ctx.ui.notify('tgx: не удалось открыть локальный сокет', 'error'));
    server.listen(path, () => chmodSync(path, 0o600));
  });
  pi.on('message_start', ({message}) => {
    if (!pending) return;
    if (message.role === 'user') {
      const content = message.content;
      const text = typeof content === 'string' ? content : content.find(c=>c.type==='text')?.text;
      pending.active = !!text?.startsWith(pending.marker);
    }
    if (pending.active && message.role === 'assistant') pending.socket.write('{"delta":""}\n');
  });
  pi.on('message_update', ({assistantMessageEvent:part},ctx) => {
    if (pending?.active && ctx.sessionManager.getSessionId()===id && part.type==='text_delta')
      pending.socket.write(JSON.stringify({delta:part.delta})+'\n');
  });
  pi.on('agent_end', (event,ctx) => {
    if (!pending) return;
    const {socket,marker} = pending;
    pending = undefined;
    const last = event.messages.at(-1);
    const user = event.messages.findLast(m => m.role === 'user');
    const content = user?.content;
    const prompt = typeof content === 'string' ? content : content?.find(c=>c.type==='text')?.text;
    if (ctx.sessionManager.getSessionId()!==id || !prompt?.startsWith(marker) || last?.role !== 'assistant' || last.stopReason!=='stop') return socket.destroy();
    const answer = last.content.flatMap(b=>b.type==='text' && !b.textSignature?.includes('commentary') ? [b.text] : []).join('\n');
    socket.end(JSON.stringify({answer})+'\n');
  });
  pi.on('session_shutdown', () => {pending?.socket.destroy();server?.close();server=undefined;});
}
