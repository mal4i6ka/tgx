import {expect, test} from 'bun:test';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {connect} from 'node:net';
import relay from '../bin/tgx_live';

const final=(text:string)=>({role:'assistant',stopReason:'stop',content:[
  {type:'thinking',thinking:'private'}, {type:'text',phase:'commentary',text:'not an answer'},
  {type:'text',textSignature:'commentary',text:'hidden'},
  {type:'text',textSignature:'{"phase":"final_answer"}',text},
]});

// Exercise the real extension and socket; only the host event sequence is synthetic.
async function turn(scenario:string) {
  const root=mkdtempSync('/tmp/tgx-compact-');
  const oldRoot=process.env.TGX_LIVE_ROOT, tty=Object.getOwnPropertyDescriptor(process.stdin,'isTTY');
  const callbacks=new Map<string,Function>();
  const ready=Promise.withResolvers<void>();
  const ctx={mode:'tui',cwd:root,agent:{kind:'main'},sessionManager:{getSessionId:()=> 'isolated'},
    isIdle:()=>true,ui:{notify:()=>ready.resolve()}};
  const fire=(name:string,data:object,context=ctx)=>callbacks.get(name)?.(data,context);
  let ask:Function;
  const api={pi:{settings:{}},on:(name:string,callback:Function)=>callbacks.set(name,callback),
    zod:{object:()=>({}),string:()=>({})},registerTool:(tool:{execute:Function})=>{ask=tool.execute;},
    async sendUserMessage(content:string){
      const owner={role:'user',attribution:'user',content};
      fire('message_start',{message:owner});
      const first=final(scenario==='long' ? 'отчёт '.repeat(32000).trim() : 'original');
      fire('message_end',{message:first});
      fire('agent_end',{isTerminal:false,messages:[owner,first]});
      if (scenario!=='missing') fire('session_compact',{});
      if (scenario==='long') fire('session_compact',{});
      const other={role:'user',content:'local terminal'};
      if(scenario==='switched') fire('message_start',{message:other});
      if(scenario==='cancel') {
        const ui={formDialog:async (_html:string,_opts:object)=>undefined};
        await ask('id',{html:'dialog'},undefined,undefined,{...ctx,toolContext:{ui},
          invokeTool:()=>ui.formDialog('dialog',{onAbandon:()=>{}})});
      }
      const last=final('follow-up');
      fire('message_end',{message:final('worker')},{...ctx,agent:{kind:'sub'}});
      fire('message_end',{message:last});
      fire('message_end',{message:last});
      const summary={role:'compactionSummary',summary:'internal'};
      if(scenario==='session') fire('session_switch',{}, {...ctx,sessionManager:{getSessionId:()=> 'other'}});
      const messages=scenario==='foreign' ? [other,last] : scenario==='aborted' ? [summary,{...last,stopReason:'aborted'}]
        : scenario==='unbound' ? [summary,final('different')] : [summary,last];
      fire('agent_end',{isTerminal:true,messages});
    }};
  try {
    process.env.TGX_LIVE_ROOT=root;
    Object.defineProperty(process.stdin,'isTTY',{value:true,configurable:true});
    relay(api as unknown as Parameters<typeof relay>[0]);
    fire('session_start',{});await ready.promise;
    const session=readFileSync(root+'/shared.id','utf8');
    const socket=connect(root+'/'+session+'.sock');
    socket.write(JSON.stringify({session,tag:'1234567890abcdef',text:'do work'})+'\n');
    // Like the Python relay, decode complete frames, not partial UTF-8 chunks.
    const chunks:Buffer[]=[];
    for await(const bytes of socket) chunks.push(bytes);
    return Buffer.concat(chunks).toString('utf8').split('\n').filter(Boolean).map(line=>JSON.parse(line));
  } finally {
    callbacks.get('session_shutdown')?.();
    if(tty) Object.defineProperty(process.stdin,'isTTY',tty); else Reflect.deleteProperty(process.stdin,'isTTY');
    if(oldRoot===undefined) delete process.env.TGX_LIVE_ROOT; else process.env.TGX_LIVE_ROOT=oldRoot;
    rmSync(root,{recursive:true,force:true});
  }
}

test('compaction retains the original and advisory follow-up exactly once', async()=>{
  expect(await turn('compact')).toEqual([{answer:'original\n\nfollow-up'}]);
});
test('cancelled form suppresses the completed answer',async()=>{
  expect(await turn('cancel')).toEqual([{answer:''}]);
});
test('long multibyte report survives two compactions and socket chunking',async()=>{
  expect(await turn('long')).toEqual([{answer:'отчёт '.repeat(32000).trim()+'\n\nfollow-up'}]);
});
for(const scenario of ['switched','session','foreign','aborted','unbound','missing'])
  test(`compacted stream cannot forward ${scenario} output`,async()=>{
    expect(await turn(scenario)).toEqual([]);
  });
