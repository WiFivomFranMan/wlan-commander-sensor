// Cosmetic local layout and input helpers; this grants no API privileges.
(()=>{
window.__WC_PANEL=true;
const installPanelHelpers=()=>{
  if(window.__wcPanelHelpersInstalled)return;
  document.documentElement.dataset.wcPanel='true';
  let last=null,drag=null,suppressClick=false,picker=null;
  const container=element=>{for(let node=element;node instanceof HTMLElement;node=node.parentElement){const css=getComputedStyle(node);if(/auto|scroll/.test(css.overflowY)&&node.scrollHeight>node.clientHeight+5)return node;}return document.scrollingElement;};
  const onScrollbar=e=>{for(let node=e.target;node instanceof HTMLElement;node=node.parentElement){const r=node.getBoundingClientRect();if(node.offsetWidth-node.clientWidth>8&&e.clientX>=r.left+node.clientLeft+node.clientWidth)return true;if(node.offsetHeight-node.clientHeight>8&&e.clientY>=r.top+node.clientTop+node.clientHeight)return true;}return e.clientX>=document.documentElement.clientWidth;};
  const closePicker=()=>{if(!picker)return;const select=picker.select;picker.dialog.remove();picker=null;delete document.documentElement.dataset.wcPicker;select.focus({preventScroll:true});};
  const openPicker=select=>{
    if(select.disabled)return;closePicker();
    const dialog=document.createElement('div');dialog.className='panel-select-dialog';dialog.setAttribute('role','dialog');dialog.setAttribute('aria-modal','true');
    const title=select.getAttribute('aria-label')||select.labels?.[0]?.querySelector('span')?.textContent||'Choose an option';dialog.setAttribute('aria-label',title);
    const header=document.createElement('header'),heading=document.createElement('strong'),cancel=document.createElement('button');heading.textContent=title;cancel.textContent='Cancel';cancel.type='button';cancel.onclick=closePicker;header.append(heading,cancel);
    const list=document.createElement('div');list.className='panel-select-options';list.tabIndex=-1;list.setAttribute('role','listbox');list.setAttribute('aria-label',title);
    let selected=null;
    for(const option of select.options){
      if(option.hidden||option.parentElement?.hidden)continue;
      const button=document.createElement('button');button.type='button';button.textContent=option.label;button.setAttribute('role','option');button.setAttribute('aria-selected',String(option.selected));button.disabled=option.disabled||option.parentElement?.tagName==='OPTGROUP'&&option.parentElement.disabled;
      if(option.parentElement?.tagName==='OPTGROUP')button.setAttribute('aria-label',option.parentElement.label+': '+option.label);
      button.onclick=()=>{if(!select.isConnected){closePicker();return;}select.selectedIndex=option.index;select.dispatchEvent(new Event('input',{bubbles:true}));select.dispatchEvent(new Event('change',{bubbles:true}));closePicker();};
      list.append(button);if(option.selected)selected=button;
    }
    dialog.append(header,list);document.documentElement.dataset.wcPicker='true';document.body.append(dialog);picker={dialog,list,select};selected?.scrollIntoView({block:'nearest'});(selected||cancel).focus({preventScroll:true});
  };
  window.__wcPanelScroll=amount=>{if(picker){picker.list.scrollBy({top:amount,behavior:'auto'});picker.list.focus({preventScroll:true});return;}const active=document.activeElement;if(active?.tagName==='IFRAME'){try{if(active.contentWindow.__wcPanelScroll){active.contentWindow.__wcPanelScroll(amount);return;}}catch{}}container(active?.matches('input,textarea')?active:last)?.scrollBy({top:amount,behavior:'auto'});};
  document.addEventListener('pointerdown',e=>{
    if(e.button!==0)return;last=e.target;drag=null;suppressClick=false;
    if(e.target.closest('select:not([multiple])'))e.preventDefault();
    // This SPI panel presents touch as a mouse. Real touch devices use browser panning.
    if(e.pointerType==='touch'||e.target.closest('input,textarea,[contenteditable=true]')||onScrollbar(e))return;
    drag={id:e.pointerId,y:e.clientY,x:e.clientX,startY:e.clientY,node:container(e.target),active:false};
  },true);
  document.addEventListener('pointermove',e=>{if(!drag||e.pointerId!==drag.id)return;const dy=drag.y-e.clientY;if(drag.active||Math.abs(drag.startY-e.clientY)>10&&Math.abs(drag.startY-e.clientY)>Math.abs(drag.x-e.clientX)){if(!drag.active)window.getSelection()?.removeAllRanges();drag.active=true;suppressClick=true;drag.node?.scrollBy({top:dy,behavior:'auto'});drag.y=e.clientY;e.preventDefault();}}, {capture:true,passive:false});
  document.addEventListener('pointerup',e=>{if(e.pointerId===drag?.id){if(drag.active)e.preventDefault();drag=null;}},true);
  document.addEventListener('pointercancel',()=>{drag=null;suppressClick=false;},true);
  document.addEventListener('click',e=>{if(suppressClick){e.preventDefault();e.stopImmediatePropagation();suppressClick=false;return;}const select=e.target.closest('select:not([multiple])');if(select){e.preventDefault();e.stopImmediatePropagation();openPicker(select);}},true);
  document.addEventListener('keydown',e=>{if(picker){
    if(e.key==='Escape'){e.preventDefault();closePicker();return;}
    const buttons=[...picker.dialog.querySelectorAll('button:not(:disabled)')];const index=buttons.indexOf(document.activeElement);
    if(e.key==='Tab'){e.preventDefault();buttons[(index+(e.shiftKey?-1:1)+buttons.length)%buttons.length]?.focus();return;}
    if(['ArrowDown','ArrowUp'].includes(e.key)){e.preventDefault();buttons[Math.max(0,Math.min(buttons.length-1,index+(e.key==='ArrowDown'?1:-1)))]?.focus();return;}
  }if(e.target.matches('select:not([multiple])')&&['Enter',' ','ArrowDown','ArrowUp'].includes(e.key)){e.preventDefault();openPicker(e.target);}},true);
  document.addEventListener('selectstart',e=>{if(drag&&!e.target.closest('input,textarea,[contenteditable=true]'))e.preventDefault();},true);
  window.addEventListener('hashchange',closePicker);
  document.addEventListener('click',e=>{const link=e.target.closest('a[target="_blank"]');if(link&&!e.defaultPrevented){e.preventDefault();location.assign(link.href);}},true);
  document.addEventListener('focusin',e=>{if(e.target.matches('input,textarea,[contenteditable=true]'))setTimeout(()=>e.target.scrollIntoView({block:'nearest'}),250);});
  window.__wcPanelHelpersInstalled=true;
};
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',installPanelHelpers,{once:true});
else installPanelHelpers();
})();
