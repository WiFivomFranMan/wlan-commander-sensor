// Local Slate input surface. No API authority or network requests.
(()=>{
  if(window.__wcSlateKeyboardInstalled)return;
  window.__wcSlateKeyboardInstalled=true;
  let editor=null;
  let surface=document;
  try{if(window.top.location.origin===location.origin)surface=window.top.document;}catch{}
  const primary="@._-!?:/=+(),'\"#";
  const punctuation="!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~";
  const other=[...punctuation].filter(c=>!primary.includes(c)).join('');

  const supported=input=>(input instanceof HTMLInputElement&&!['checkbox','radio','range','file','submit','button','hidden','color','date','time','datetime-local','month','week'].includes(input.type)||input instanceof HTMLTextAreaElement)&&!input.disabled&&!input.readOnly;
  const setter=input=>Object.getOwnPropertyDescriptor(input instanceof HTMLTextAreaElement?HTMLTextAreaElement.prototype:HTMLInputElement.prototype,'value').set;
  function change(value,start){
    const e=editor;if(!e||!e.input.isConnected)return;
    setter(e.input).call(e.input,value);e.input.dispatchEvent(new Event('input',{bubbles:true}));
    e.input.focus({preventScroll:true});try{e.input.setSelectionRange(start,start);}catch{}preview();
  }
  function insert(text){
    const e=editor;if(!e)return;
    const value=e.input.value,start=e.input.selectionStart??value.length,end=e.input.selectionEnd??start;
    if(text==='\n'&&!(e.input instanceof HTMLTextAreaElement))return;
    const next=value.slice(0,start)+text+value.slice(end);
    if(e.input.maxLength>=0&&next.length>e.input.maxLength)return;
    change(next,start+text.length);
  }
  function erase(){
    const e=editor;if(!e)return;
    const value=e.input.value,start=e.input.selectionStart??value.length,end=e.input.selectionEnd??start;
    const previous=start===end?[...value.slice(0,start)].slice(0,-1).join('').length:start;
    change(value.slice(0,previous)+value.slice(end),previous);
  }
  function preview(){
    const e=editor;if(!e)return;
    const label=e.input.getAttribute('aria-label')||e.input.labels?.[0]?.querySelector('span')?.textContent||'Text';
    const value=e.secret&&!e.revealed?'•'.repeat(Math.min(e.input.value.length,24)):e.input.value.slice(-28);
    e.preview.textContent=label+': '+value;
  }
  function close(commit){
    const e=editor;if(!e)return;
    editor=null;e.dialog.remove();delete surface.documentElement.dataset.wcSlateKeyboard;
    // Reuse the console editor's Done/Cancel behavior; never submit a form.
    const actions=e.input.closest('.panel-active-field')?.querySelectorAll('.panel-edit-actions button');
    if(actions?.length===2)actions[commit?0:1].click();
    else{if(!commit){setter(e.input).call(e.input,e.original);e.input.dispatchEvent(new Event('input',{bubbles:true}));}e.input.blur();}
  }
  function button(label,name,action){
    const b=document.createElement('button');b.type='button';b.textContent=label;b.setAttribute('aria-label',name);
    b.addEventListener('pointerdown',e=>e.preventDefault());b.addEventListener('click',action);return b;
  }
  function draw(){
    const e=editor;if(!e)return;
    e.shift.textContent=e.mode==='letters'?(e.upper?'abc':'Shift'):(e.mode==='symbols'?'#+=':'123');
    e.shift.setAttribute('aria-label',e.mode==='letters'?'Change case':'More symbols');
    e.modeButton.textContent=e.mode==='letters'?'123':'ABC';
    e.grid.replaceChildren();
    e.grid.classList.toggle('wc-qwerty',e.mode==='letters');
    if(e.mode==='letters'){
      // Ten columns are necessary for familiar QWERTY on this 320px panel.
      // Letter keys are 32px wide and 44px tall; action keys remain >=44px.
      for(const letters of ['qwertyuiop','asdfghjkl','zxcvbnm']){
        const row=document.createElement('div');row.className='wc-key-row';
        for(const letter of letters){const c=e.upper?letter.toUpperCase():letter;row.append(button(c,c,()=>insert(c)));}
        e.grid.append(row);
      }
      const row=document.createElement('div');row.className='wc-key-row wc-key-space';
      row.append(button('@','@',()=>insert('@')),button('.','.',()=>insert('.')),button('␣','Space',()=>insert(' ')),button('⌫','Backspace',erase));e.grid.append(row);
    }else{
      const characters=[...(e.mode==='symbols'?'1234567890'+primary:'123456789'+other+'\n')];
      for(const c of characters)e.grid.append(button(c==='\n'?'↵':c,c==='\n'?'New line':c,()=>insert(c)));
      e.grid.append(button('␣','Space',()=>insert(' ')),button('⌫','Backspace',erase));
    }
    preview();
  }
  function open(input){
    if(editor?.input===input)return;if(editor)close(true);
    const dialog=document.createElement('div');dialog.id='wc-slate-keyboard';dialog.className='wc-slate-keyboard';dialog.setAttribute('role','dialog');dialog.setAttribute('aria-label','Large touch keyboard');
    const header=document.createElement('header'),grid=document.createElement('div'),text=document.createElement('div');
    grid.className='wc-key-grid';text.className='wc-key-preview';text.setAttribute('role','status');
    const shift=button('Shift','Change case',()=>{if(!editor)return;if(editor.mode==='letters')editor.upper=!editor.upper;else editor.mode=editor.mode==='symbols'?'more':'symbols';draw();});
    const mode=button('123','Letters or numbers',()=>{if(!editor)return;editor.mode=editor.mode==='letters'?'symbols':'letters';draw();});
    const secret=input.type==='password'||input.dataset.wcSecret==='true';
    header.append(shift,mode);
    if(secret){
      const reveal=button('Show','Show password',()=>{if(!editor)return;editor.revealed=!editor.revealed;reveal.textContent=editor.revealed?'Hide':'Show';reveal.setAttribute('aria-label',editor.revealed?'Hide password':'Show password');reveal.setAttribute('aria-pressed',String(editor.revealed));preview();});
      reveal.setAttribute('aria-pressed','false');header.append(reveal);header.className='wc-secret-header';
    }
    header.append(button('Done','Done',()=>close(true)),button('Cancel','Cancel',()=>close(false)));
    dialog.append(header,text,grid);surface.body.append(dialog);
    editor={input,original:input.value,dialog,grid,preview:text,shift,modeButton:mode,mode:'letters',upper:false,secret,revealed:false};
    surface.documentElement.dataset.wcSlateKeyboard='true';draw();
  }
  document.addEventListener('focusin',e=>{if(supported(e.target))open(e.target);});
  document.addEventListener('input',()=>preview());
  document.addEventListener('focusout',()=>setTimeout(()=>{if(editor&&document.activeElement!==editor.input)close(true);},0));
  window.addEventListener('hashchange',()=>close(true));
  window.addEventListener('pagehide',()=>close(true));
  document.addEventListener('keydown',e=>{if(editor&&e.key==='Escape'){e.preventDefault();close(false);}});
})();
