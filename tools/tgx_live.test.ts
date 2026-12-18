import {expect, test} from 'bun:test';
import {mkdtempSync, readFileSync, rmSync} from 'node:fs';
import {connect} from 'node:net';
import relay from '../bin/tgx_live';

test('agent messages, worker events and intermediate ends cannot detach a Telegram turn', async () => {
  const root=mkdtempSync('/tmp/tgx-stream-');
  const oldRoot=process.env.TGX_LIVE_ROOT, tty=Object.getOwnPropertyDescriptor(process.stdin,'isTTY');
  const callbacks=new Map<string,Function>();
  const ready=Promise.withResolvers<void>();
  const ctx={mode:'tui',cwd:root,agent:{kind:'main'},sessionManager:{getSessionId:()=> 'isolated'},
    isIdle:()=>true,ui:{notify:()=>ready.resolve()}};
  const fire=(name:string,data:object,context=ctx)=>callbacks.get(name)!(data,context);
  const todo=(status:string)=>({role:'toolResult',toolName:'todo',details:{phases:[{tasks:[{status,content:'Publish'}]}]}});
  const api={pi:{settings:{}},on:(name:string,callback:Function)=>callbacks.set(name,callback),
    zod:{object:()=>({}),string:()=>({})},registerTool:()=>{},async sendUserMessage(content:string){
      const owner={role:'user',attribution:'user',content};
      fire('message_start',{message:owner});
      fire('message_end',{message:todo('in_progress')});
      const synthetic={role:'user',synthetic:true,content:'internal'};
      const injected={role:'user',attribution:'agent',content:'parallel'};
      for(const message of [synthetic,injected,{role:'custom',customType:'async-result',content:'private'}])
        fire('message_start',{message});
      fire('agent_end',{isTerminal:false,messages:[owner,synthetic]});
      fire('message_end',{message:todo('private')},{...ctx,agent:{kind:'sub'}});
      fire('message_end',{message:todo('completed')});
      fire('message_end',{message:{role:'assistant',stopReason:'toolUse',content:[{type:'text',text:'step'}]}});
      fire('agent_end',{isTerminal:true,messages:[owner,synthetic,injected,
        {role:'assistant',stopReason:'stop',content:[{type:'text',text:'complete'}]}]});
    }};
  try {
    process.env.TGX_LIVE_ROOT=root;
    Object.defineProperty(process.stdin,'isTTY',{value:true,configurable:true});
    relay(api as unknown as Parameters<typeof relay>[0]);
    fire('session_start',{});await ready.promise;
    const session=readFileSync(root+'/shared.id','utf8');
    const socket=connect(root+'/'+session+'.sock');
    socket.write(JSON.stringify({session,tag:'1234567890abcdef',text:'do work'})+'\n');
    let output='';for await (const bytes of socket) output+=bytes;
    expect(output.trim().split('\n').map(line=>JSON.parse(line))).toEqual([
      {todos:todo('in_progress').details.phases},{todos:todo('completed').details.phases},
      {report:'step'},{answer:'complete'}]);
  } finally {
    callbacks.get('session_shutdown')?.();
    if(tty) Object.defineProperty(process.stdin,'isTTY',tty); else Reflect.deleteProperty(process.stdin,'isTTY');
    if(oldRoot===undefined) delete process.env.TGX_LIVE_ROOT; else process.env.TGX_LIVE_ROOT=oldRoot;
    rmSync(root,{recursive:true,force:true});
  }
});
