(() => {
'use strict';
const byId=id=>document.getElementById(id),login=byId('telegram-login'),guest=byId('guest-login'),choices=byId('auth-choices'),challenge=byId('telegram-challenge'),status=byId('auth-status'),retry=byId('telegram-retry'),openTelegram=byId('open-telegram'),timer=byId('challenge-timer');
let current=null,pollTimer=null,clockTimer=null,checking=false,starting=false,generation=0;
const storageKey='antarctic-login-challenge';
const expiryMs=value=>{const numeric=Number(value);if(Number.isFinite(numeric)&&numeric>0)return numeric<1e12?numeric*1000:numeric;return Date.parse(value)};
async function request(url,method='GET'){
 const response=await fetch(url,{method,credentials:'same-origin',cache:'no-store'});let data={};try{data=await response.json()}catch(_){}
 if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'Не удалось выполнить запрос. Попробуйте ещё раз.');return data;
}
function forget(){try{sessionStorage.removeItem(storageKey)}catch(_){}}
function stop(){clearTimeout(pollTimer);clearInterval(clockTimer);pollTimer=clockTimer=null}
function ended(message){stop();forget();current=null;status.textContent=message;retry.hidden=false;openTelegram.hidden=true;timer.textContent=''}
function tick(){if(!current)return;const seconds=Math.max(0,Math.ceil((expiryMs(current.expires_at)-Date.now())/1000));timer.textContent='Код действует ещё '+Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0');if(!seconds)ended('Срок действия кода истёк. Получите новый код.')}
async function check(){if(!current||checking||document.hidden)return;checking=true;const localGeneration=generation;try{
 const data=await request('/auth/telegram/status');if(localGeneration!==generation||!current)return;
 if(data.status==='approved'){
   status.textContent='Вход подтверждён. Открываем кабинет…';
   try{const result=await request('/auth/telegram/finish','POST');if(localGeneration!==generation)return;stop();forget();current=null;location.assign(result.redirect||'/shop')}
   catch(error){if(localGeneration!==generation)return;const user=await request('/api/me');if(user.authenticated){stop();forget();current=null;location.assign('/shop')}else throw error}
 }else if(data.status==='denied')ended('Вход отклонён в Telegram. Вы можете получить новый код.');
 else if(data.status==='expired')ended('Срок действия кода истёк. Получите новый код.');
 else if(data.status==='claimed')status.textContent='Бот получил код. Подтвердите вход кнопкой в Telegram.';
 else status.textContent='Ожидаем подтверждения. В Telegram нажмите «Старт», затем «Подтвердить вход».';
 }catch(error){if(localGeneration===generation&&current)status.textContent=error.message+' Проверяем соединение повторно…'}finally{checking=false;if(current)pollTimer=setTimeout(check,2000)}}
function show(data){current=data;choices.hidden=true;challenge.hidden=false;retry.hidden=true;openTelegram.hidden=false;byId('login-code').textContent=data.code;openTelegram.href=data.bot_url;const bot=byId('telegram-bot-name');bot.href=data.bot_url;bot.textContent='@'+new URL(data.bot_url).pathname.slice(1);status.textContent='В Telegram нажмите «Старт», затем подтвердите вход. Кабинет откроется автоматически.';try{sessionStorage.setItem(storageKey,JSON.stringify(data))}catch(_){}tick();if(current)clockTimer=setInterval(tick,1000);check()}
async function start(){if(starting)return;starting=true;generation++;stop();current=null;login.disabled=retry.disabled=guest.disabled=true;status.textContent='Создаём код входа…';const popup=window.open('about:blank','_blank');if(popup){popup.opener=null;try{popup.document.title='Открываем Telegram…';popup.document.body.textContent='Открываем Telegram…'}catch(_){}}
 try{const data=await request('/auth/telegram/start','POST');const target=new URL(data.bot_url,location.href);if(target.origin!=='https://t.me'||!data.code||!Number.isFinite(expiryMs(data.expires_at)))throw new Error('Не удалось получить ссылку входа. Попробуйте ещё раз.');show(data);if(popup&&!popup.closed)popup.location.replace(data.bot_url);else openTelegram.focus()}
 catch(error){popup?.close();status.textContent=error.message;if(!choices.hidden)login.focus();else retry.hidden=false}
 finally{starting=false;login.disabled=retry.disabled=guest.disabled=false}}
login.addEventListener('click',start);retry.addEventListener('click',start);
byId('other-login').addEventListener('click',async()=>{generation++;stop();forget();current=null;choices.hidden=false;challenge.hidden=true;status.textContent='';login.disabled=guest.disabled=true;try{await request('/auth/telegram/cancel','POST')}catch(_){}finally{login.disabled=guest.disabled=false;login.focus()}});
byId('copy-login-code').addEventListener('click',async()=>{if(!byId('login-code').textContent)return;try{await navigator.clipboard.writeText(byId('login-code').textContent);status.textContent='Код скопирован. Отправьте его боту и подтвердите вход.'}catch(_){const selection=getSelection(),range=document.createRange();range.selectNodeContents(byId('login-code'));selection.removeAllRanges();selection.addRange(range);status.textContent='Код выделен. Скопируйте его и отправьте боту.'}});
guest.addEventListener('click',async()=>{guest.disabled=true;status.textContent='Открываем каталог…';try{await request('/auth/telegram/cancel','POST').catch(()=>{});const result=await request('/auth/guest','POST');forget();location.assign(result.redirect||'/shop')}catch(error){guest.disabled=false;status.textContent=error.message}});
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&current){clearTimeout(pollTimer);check()}});
try{const saved=JSON.parse(sessionStorage.getItem(storageKey)||'null');if(saved?.code&&new URL(saved.bot_url).origin==='https://t.me'&&expiryMs(saved.expires_at)>Date.now())show(saved);else forget()}catch(_){forget()}
})();
