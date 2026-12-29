import{i as d}from"./DEyVOuYo.js";import{i as U,j as $,a as i,s as f,c as A,n as R,r as j,f as b,o as m,t as p,g}from"./BDUOGJt1.js";import{p as h}from"./BQ70IIzu.js";var u=b('<p class="mt-1"> </p>'),C=b(`<div class="rounded-xl border border-[var(--warning)]/40 p-3 text-sm" role="status"><p class="font-semibold">Some recordings use earlier or unverified settings.</p> <!> <!> <p class="mt-1">“Continue unfinished audio” deliberately keeps these recordings. Use
      “Refresh changed audio…” to regenerate them with the current voice and
      settings. Existing takes remain available for playback and selection.</p></div>`);function z(_,l){let r=h(l,"settingsStale",3,0),t=h(l,"identityUnknown",3,0);var c=U(),k=$(c);{var x=s=>{var o=C(),v=f(A(o),2);{var w=e=>{var a=u(),n=m(a);p(()=>g(n,`${r()??""}
        ${r()===1?"block has":"blocks have"} audio from different generation
        settings or an older voice reference.`)),i(e,a)};d(v,e=>{r()&&e(w)})}var y=f(v,2);{var S=e=>{var a=u(),n=m(a);p(()=>g(n,`${t()??""}
        ${t()===1?"older take was":"older takes were"} made with
        earlier settings, or ${t()===1?"its":"their"} saved settings
        could not be verified.`)),i(e,a)};d(y,e=>{t()&&e(S)})}R(2),j(o),i(s,o)};d(k,s=>{(r()||t())&&s(x)})}i(_,c)}export{z as A};
