// tgx managed Telegram relay, installed with tgx live --install
import {createServer, type Socket, type Server} from 'node:net';
import type {ExtensionAPI, ExtensionContext, ExtensionFormDialogResult} from '@oh-my-pi/pi-coding-agent';
import {chmodSync, readFileSync, rmSync, writeFileSync, existsSync} from 'node:fs';
import {basename, join} from 'node:path';
import {randomBytes} from 'node:crypto';

export default function relay(pi: ExtensionAPI) {
  const config = join(import.meta.dir, '.tgx-live.json');
  const global = existsSync(config);
  // An explicit tgx live invocation loads its own extension, not both copies.
  if (global && (process.env.TGX_NO_AUTO === '1' || process.env.TGX_LIVE_ROOT)) return;
  const root = global ? JSON.parse(readFileSync(config,'utf8')).root : process.env.TGX_LIVE_ROOT;
  if (typeof root !== 'string' || !root) return;
  const selection = join(root,'shared.id');
  let pending: {socket: Socket, marker:string, active:boolean, cancelled?:boolean} | undefined;
  let question: {id:string, html:string, finish:(result?:ExtensionFormDialogResult)=>void} | undefined;
  let server: Server | undefined;
  let id = '', key = '';

  function selected() {
    try { return !!key && readFileSync(selection, 'utf8').trim() === key; }
    catch { return false; }
  }

  // Delegate to omp's own ask for validation, timeouts, rendering, and tool results.
  // Only its matching user form is mirrored, never approval dialogs or arbitrary tool arguments.
  if (process.stdin.isTTY) pi.registerTool({
    name:'ask', label:'Ask', approval:'read', loadMode:'discoverable', strict:true,
    description:`Ask the user to fill in one short HTML <form> only for tradeoffs they must decide.
Use <fieldset><legend>Question</legend><label><input type="radio" name="choice" value="a">Option</label></fieldset>.
Repeat the same name for one group. Use checkboxes for multiple answers, select for lists, named text inputs or textarea for free text.
Wrap controls in labels. Put context in paragraphs. No scripts, styles or buttons. Preselect the recommended option with checked/selected.
Use <booldeck><card name="item">Question?</card></booldeck> for quick yes/no decisions. Use no other fields in a deck.
The result is JSON by name. Do not request passwords, credentials or secret keys.`,
    parameters: pi.zod.object({html:pi.zod.string()}),
    async execute(_call,params,_signal,_update,ctx) {
      const ui=ctx.toolContext?.ui;
      if (!ctx.invokeTool) throw new Error('tgx live: native omp ask is unavailable');
      if (!ui?.formDialog || !selected() || ctx.agent.kind==='sub' || ctx.sessionManager.getSessionId()!==id)
        return ctx.invokeTool(params);
      const native=ui.formDialog.bind(ui);
      const descriptor=Object.getOwnPropertyDescriptor(ui,'formDialog');
      const restore=()=>{
        if (Object.getOwnPropertyDescriptor(ui,'formDialog')?.value!==mirror) return;
        if (descriptor) Object.defineProperty(ui,'formDialog',descriptor);
        else delete ui.formDialog;
      };
      const mirror:typeof native=async (html,options)=>{
        if (html!==params.html || !selected() || question || options?.signal?.aborted || !options?.onAbandon)
          return native(html,options);
        restore();
        const stop=new AbortController();
        const signal=options?.signal ? AbortSignal.any([options.signal,stop.signal]) : stop.signal;
        const token=randomBytes(8).toString('hex');
        const {promise:remote,resolve:finish}=Promise.withResolvers<ExtensionFormDialogResult|undefined>();
        question={id:token, html, finish};
        const turn=pending;
        const heartbeat=turn && setInterval(()=>turn.socket.write('{"waiting":true}\n'),60000);
        try {
          const result=await Promise.race([remote,native(html,{...options,signal})]);
          if (!result && turn?.active && !options.signal?.aborted) turn.cancelled=true;
          return result;
        } finally {
          clearInterval(heartbeat);
          if (question?.id===token) question=undefined;
          stop.abort();
        }
      };
      Object.defineProperty(ui,'formDialog',{configurable:true,writable:true,value:mirror});
      try { return await ctx.invokeTool(params); }
      finally { restore(); }
    }
  });

  function close() {
    question=undefined;
    pending?.socket.destroy(); pending=undefined;
    server?.close(); server=undefined;
    if (!key) return;
    try {
      if (readFileSync(selection,'utf8')===key) rmSync(selection);
    } catch (e) { if ((e as NodeJS.ErrnoException).code!=='ENOENT') throw e; }
    key='';
  }

  function open(ctx: ExtensionContext) {
    if (ctx.mode !== 'tui' || ctx.agent.kind === 'sub') return;
    const session = ctx.sessionManager.getSessionId();
    if (!session || (server && id===session)) return;
    close();
    id=session;
    const tag = key = randomBytes(8).toString('hex');
    const path=join(root,tag+'.sock');
    const own = server = createServer(socket => {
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
          if (request.session !== tag || key!==tag || ctx.sessionManager.getSessionId() !== session) return socket.destroy();
          if (request.ask && request.ping) {
            const q=selected() ? question : undefined;
            if (request.ask===true)
              return socket.end(JSON.stringify({question:q && {id:q.id,html:q.html}}));
            const {id:ticket,data,cancel}=request.ask;
            if (!q || q.id!==ticket || (!cancel && (!data || typeof data!=='object' || Array.isArray(data))))
              return socket.end('{"accepted":false}');
            question=undefined;
            q.finish(cancel ? undefined : {data});
            return socket.end('{"accepted":true}');
          }
          if (!request.ping && question && selected()) return socket.end('{"answer":"Ответьте на вопрос omp в сообщении с кнопками."}\n');
          if (request.ping) return socket.end(JSON.stringify({session,project:basename(ctx.cwd),title:pi.getSessionName?.() || '',busy:!!pending || !ctx.isIdle()}));
          if (pending || !ctx.isIdle()) return socket.end(JSON.stringify({answer:'Терминал занят. Повторите запрос после ответа.'})+'\n');
          if (typeof request.text !== 'string' || !/^[a-f0-9]{16}$/.test(request.tag)) return socket.destroy();
          const marker = `[Telegram ${request.tag}]`;
          pending = {socket, marker, active:false};
          socket.once('close', () => { if (pending?.socket === socket) pending = undefined; });
          Promise.resolve(pi.sendUserMessage(`${marker} ${request.text}`)).catch(() => socket.destroy());
        } catch { socket.destroy(); }
      });
    });
    own.on('error', () => ctx.ui.notify('tgx: не удалось открыть локальный сокет', 'error'));
    own.listen(path, () => {
      if (server!==own) return;
      chmodSync(path, 0o600);
      try {
        writeFileSync(selection,tag,{mode:0o600,flag:'wx'});
        ctx.ui.notify('Telegram подключён · /private в боте для выхода','info');
      } catch (e) {
        if ((e as NodeJS.ErrnoException).code!=='EEXIST') throw e;
        ctx.ui.notify('Сессия доступна в Telegram → /sessions','info');
      }
    });
  }
  pi.on('session_start', (_,ctx) => open(ctx));
  pi.on('session_switch', (_,ctx) => open(ctx));
  pi.on('message_start', ({message}) => {
    if (!pending) return;
    if (message.role === 'user') {
      const content = message.content;
      const text = typeof content === 'string' ? content : content.find(c=>c.type==='text')?.text;
      pending.active = !!text?.startsWith(pending.marker);
    }
    if (pending.active && message.role === 'assistant') pending.socket.write('{"delta":""}\n');
  });
  pi.on('message_end', ({message},ctx) => {
    if (!pending?.active || ctx.sessionManager.getSessionId()!==id) return;
    if (message.role==='assistant' && message.stopReason==='toolUse') {
      // Commit only completed public prose, never deltas, tool arguments or reasoning.
      const report = message.content.flatMap(b => {
        if (b.type!=='text') return [];
        let phase = 'phase' in b ? b.phase : undefined;
        if (b.textSignature?.startsWith('{')) {
          try { phase = JSON.parse(b.textSignature).phase ?? phase; }
          catch { return []; }
        }
        return phase==null || phase==='commentary' ? [b.text] : [];
      }).join('\n').trim();
      if (report) pending.socket.write(JSON.stringify({report})+'\n');
      return;
    }
    if (message.role!=='toolResult' || message.toolName!=='todo' || message.isError) return;
    const phases = (message.details as {phases?:unknown} | undefined)?.phases;
    if (Array.isArray(phases)) pending.socket.write(JSON.stringify({todos:phases})+'\n');
  });
  pi.on('message_update', ({assistantMessageEvent:part},ctx) => {
    if (pending?.active && ctx.sessionManager.getSessionId()===id && part.type==='text_delta')
      pending.socket.write(JSON.stringify({delta:part.delta})+'\n');
  });
  pi.on('agent_end', (event,ctx) => {
    if (!pending) return;
    const {socket,marker,cancelled} = pending;
    pending = undefined;
    if (cancelled) return socket.end('{"answer":""}\n');
    // Advisory records can follow the answer. Bind to the user turn before
    // the final assistant message, not to the last record in the transcript.
    const index = event.messages.findLastIndex(m => m.role === 'assistant');
    const last = event.messages[index];
    const start = event.messages.findLastIndex((m,i) => i < index && m.role === 'user');
    const user = event.messages[start];
    const content = user?.content;
    const prompt = typeof content === 'string' ? content : content?.find(c=>c.type==='text')?.text;
    if (ctx.sessionManager.getSessionId()!==id || !prompt?.startsWith(marker) || last?.role !== 'assistant' || last.stopReason!=='stop') return socket.destroy();
    // A follow-up after an advisory must not replace the original report.
    const answer = event.messages.slice(start+1,index+1).flatMap(m => {
      if (m.role!=='assistant' || m.stopReason!=='stop') return [];
      const text = m.content.flatMap(b=>b.type==='text' && !b.textSignature?.includes('commentary') &&
        (!('phase' in b) || !b.phase || b.phase==='final_answer') ? [b.text] : []).join('\n').trim();
      return text ? [text] : [];
    }).join('\n\n');
    socket.end(JSON.stringify({answer})+'\n');
  });
  pi.on('session_shutdown', close);
}
