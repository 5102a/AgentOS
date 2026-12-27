// The local frame is sandboxed. Only its version and layout cross this boundary.
function checkQuota(){
 const host=$('#quota-home');
 if(!host || document.hidden)return;
 const pending=host.querySelector('.checking');
 if(pending){
  if(Date.now()-Number(pending.dataset.started)<8000)return;
  pending.remove();
  host.querySelector('small').textContent='未收到额度更新，正在重试。';
  host.querySelector('small').hidden=false;
 }
 const frame=document.createElement('iframe');
 frame.title='额度监控与调度推荐';
 frame.setAttribute('sandbox','allow-scripts');
 frame.className='checking';
 frame.dataset.started=Date.now();
 frame.src='./额度面板.html?v='+Date.now();
 host.append(frame);
}
window.addEventListener('message',event=>{
 const host=$('#quota-home'),msg=event.data;
 if(!host || !msg || msg.quotaPanel!==1 || !Number.isInteger(msg.height) ||
    msg.height<1 || msg.height>50000 || typeof msg.rev!=='string' || msg.rev.length!==44)return;
 const frame=Array.from(host.querySelectorAll('iframe')).find(f=>f.contentWindow===event.source);
 if(!frame)return;
 const current=host.querySelector('.showing');
 host.querySelector('small').hidden=true;
 if(current && current!==frame){
  if(current.dataset.rev===msg.rev){frame.remove();return}
  current.remove();
 }
 frame.dataset.rev=msg.rev;
 frame.style.height=msg.height+'px';
 frame.className='showing';
});
setInterval(checkQuota,10000);
document.addEventListener('visibilitychange',checkQuota);
window.addEventListener('pageshow',checkQuota);
