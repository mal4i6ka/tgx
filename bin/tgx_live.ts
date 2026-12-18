// tgx managed Telegram relay, installed with tgx live --install
import {createServer, type Socket, type Server} from 'node:net';
import type {ExtensionAPI, ExtensionContext, ExtensionFormDialogResult} from '@oh-my-pi/pi-coding-agent';
import {chmodSync, readFileSync, rmSync, writeFileSync, existsSync} from 'node:fs';
import {basename, join} from 'node:path';
import {randomBytes} from 'node:crypto';

function ownerPrompt(m:{role:string,synthetic?:boolean,attribution?:string}) {
  return m.role==='user' && !m.synthetic && m.attribution!=='agent';
}

function finalText(blocks:readonly {type:string,text?:string,phase?:string|null,textSignature?:string}[]) {
  return blocks.flatMap(b=>{
    if (b.type!=='text' || !b.text || b.textSignature?.includes('commentary')) return [];
    let phase=b.phase;
    if (b.textSignature?.startsWith('{')) {
      try { phase=JSON.parse(b.textSignature).phase ?? phase; }
      catch { return []; }
    }
    return phase==null || phase==='final_answer' ? [b.text] : [];
  }).join('\n').trim();
}

export default function relay(pi: ExtensionAPI) {
  const config = join(import.meta.dir, '.tgx-live.json');
  const global = existsSync(config);
  // An explicit tgx live invocation loads its own extension, not both copies.
  if (global && (process.env.TGX_NO_AUTO === '1' || process.env.TGX_LIVE_ROOT)) return;
  const root = global ? JSON.parse(readFileSync(config,'utf8')).root : process.env.TGX_LIVE_ROOT;
  if (typeof root !== 'string' || !root) return;
  const selection = join(root,'shared.id');
  let pending: {socket: Socket, marker:string, active:boolean, cancelled?:boolean,
    compacted?:boolean, answers:string[]} | undefined;
  let question: {id:string, html:string, finish:(result?:ExtensionFormDialogResult)=>void} | undefined;
  let localTicket: string | undefined;
  const finals: {ticket:string,answer:string}[]=[];
  let server: Server | undefined;
  let id = '', key = '';

  function monitored() {
    if (!key) return false;
    let target: string;
    try { target = readFileSync(selection,'utf8').trim(); }
    catch { return false; }
    return target===key || (target!=='private' && existsSync(join(root,`watch-${key}`)));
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
      if (!ui?.formDialog || ctx.agent.kind==='sub' || ctx.sessionManager.getSessionId()!==id)
        return ctx.invokeTool(params);
      const native=ui.formDialog.bind(ui);
      const descriptor=Object.getOwnPropertyDescriptor(ui,'formDialog');
      const restore=()=>{
        if (Object.getOwnPropertyDescriptor(ui,'formDialog')?.value!==mirror) return;
        if (descriptor) Object.defineProperty(ui,'formDialog',descriptor);
        else delete ui.formDialog;
      };
      const mirror:typeof native=async (html,options)=>{
        // A question can already be open when the owner enables supervision.
        // Keep the form local; authorize every socket read and write separately.
        if (html!==params.html || question || options?.signal?.aborted || !options?.onAbandon)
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
    localTicket=undefined;
    finals.length=0;
    pending?.socket.destroy(); pending=undefined;
    server?.close(); server=undefined;
    if (!key) return;
    rmSync(join(root,`watch-${key}`),{force:true});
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
            const q=monitored() ? question : undefined;
            if (request.ask===true) {
              // A local prompt has no waiting Telegram socket. Deliver its final on the
              // existing question channel, never on a subsequent user prompt.
              const final=monitored() ? finals[0] : undefined;
              return socket.end(JSON.stringify({project:basename(ctx.cwd),session,supervision:true,
                question:q && {id:q.id,html:q.html},final}));
            }
            if (request.ask.ack) {
              const accepted=monitored() && finals[0]?.ticket===request.ask.ack;
              if (accepted) finals.shift();
              return socket.end(JSON.stringify({accepted}));
            }
            const {id:ticket,data,cancel}=request.ask;
            if (!q || q.id!==ticket || (!cancel && (!data || typeof data!=='object' || Array.isArray(data))))
              return socket.end('{"accepted":false}');
            question=undefined;
            if (!pending) localTicket=cancel ? undefined : ticket;
            q.finish(cancel ? undefined : {data});
            return socket.end('{"accepted":true}');
          }
          if (!request.ping && question && monitored()) return socket.end('{"answer":"Ответьте на вопрос omp в сообщении с кнопками."}\n');
          if (request.ping) return socket.end(JSON.stringify({session,project:basename(ctx.cwd),supervision:true,title:pi.getSessionName?.() || '',busy:!!pending || !ctx.isIdle()}));
          if (pending || !ctx.isIdle()) return socket.end(JSON.stringify({answer:'Терминал занят. Повторите запрос после ответа.'})+'\n');
          if (typeof request.text !== 'string' || !/^[a-f0-9]{16}$/.test(request.tag)) return socket.destroy();
          const marker = `[Telegram ${request.tag}]`;
          pending = {socket, marker, active:false, answers:[]};
          socket.once('close', () => { if (pending?.socket === socket) pending = undefined; });
          Promise.resolve(pi.sendUserMessage(`${marker} ${request.text}`)).catch(() => socket.destroy());
        } catch { socket.destroy(); }
      });
    });
    own.on('error', () => ctx.ui.notify('tgx: не удалось открыть локальный сокет', 'error'));
    own.listen(path, () => {
      if (server!==own) return;
      chmodSync(path, 0o600);
      if (process.env.TGX_SUPERVISED==='1')
        writeFileSync(join(root,`watch-${tag}`), '', {mode:0o600,flag:'wx'});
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
  pi.on('session_compact', (_,ctx) => {
    if (pending?.active && ctx.agent.kind==='main' && ctx.sessionManager.getSessionId()===id)
      pending.compacted=true;
  });
  pi.on('message_start', ({message},ctx) => {
    if (ctx.agent.kind!=='main' || ctx.sessionManager.getSessionId()!==id) return;
    if (ownerPrompt(message)) localTicket=undefined;
    if (!pending) return;
    if (message.role==='user' && ownerPrompt(message)) {
      const content = message.content;
      const text = typeof content === 'string' ? content : content.find(c=>c.type==='text')?.text;
      pending.active = !!text?.startsWith(pending.marker);
      if (!pending.active) {
        pending.answers.length=0;
        pending.compacted=false;
      }
    }
    if (pending.active && message.role === 'assistant') pending.socket.write('{"delta":""}\n');
  });
  pi.on('message_end', ({message},ctx) => {
    if (ctx.agent.kind!=='main' || !pending?.active || ctx.sessionManager.getSessionId()!==id) return;
    if (message.role==='assistant' && message.stopReason==='stop') {
      const text=finalText(message.content);
      if (text && pending.answers.at(-1)!==text) pending.answers.push(text);
      return;
    }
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
    if (ctx.agent.kind==='main' && pending?.active && ctx.sessionManager.getSessionId()===id && part.type==='text_delta')
      pending.socket.write(JSON.stringify({delta:part.delta})+'\n');
  });
  pi.on('agent_end', (event,ctx) => {
    if (event.isTerminal===false || ctx.agent.kind!=='main' || ctx.sessionManager.getSessionId()!==id) return;
    const turn=pending, ticket=localTicket;
    pending=undefined;
    localTicket=undefined;
    if (!turn && (!ticket || !monitored())) return;
    if (turn?.cancelled) return turn.socket.end('{"answer":""}\n');
    // Advisory records can follow the answer. Bind to the user turn before
    // the final assistant message, not to the last record in the transcript.
    const index = event.messages.findLastIndex(m => m.role === 'assistant');
    const last = event.messages[index];
    const start = event.messages.findLastIndex((m,i) => i < index && ownerPrompt(m));
    const user = event.messages[start];
    const content = user?.content;
    const prompt = typeof content === 'string' ? content : content?.find(c=>c.type==='text')?.text;
    if (last?.role!=='assistant' || last.stopReason!=='stop' ||
        (turn && (!turn.active || (start>=0 && !prompt?.startsWith(turn.marker))))) return turn?.socket.destroy();
    // Compaction can drop the owner prompt. Never replay the remaining history
    // without a marker: only use finals observed on this socket, with a matching tail.
    const bound=turn?.compacted && turn.answers.length && turn.answers.at(-1)===finalText(last.content);
    if (start<0 && !bound) return turn?.socket.destroy();
    const answer = bound ? turn.answers.join('\n\n') : event.messages.slice(start+1,index+1).flatMap(m => {
      if (m.role!=='assistant' || m.stopReason!=='stop') return [];
      const text=finalText(m.content);
      return text ? [text] : [];
    }).filter((text,i,parts)=>!i || text!==parts[i-1]).join('\n\n');
    if (turn) turn.socket.end(JSON.stringify({answer})+'\n');
    else if (ticket && answer) finals.push({ticket,answer});
  });
  pi.on('session_shutdown', close);
}
