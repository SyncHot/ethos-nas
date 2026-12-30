/* SFTP Management App */
(function(){
  const $ = (s, p=document)=>p.querySelector(s);
  const $$ = (s, p=document)=>[...p.querySelectorAll(s)];
  const API = '/api/sftp';
  async function api(path, method='GET', body){
    const r = await fetch(API+path, {method, headers:{'Content-Type':'application/json'}, body: body?JSON.stringify(body):undefined});
    if(!r.ok) throw new Error(await r.text());
    return r.json();
  }
  async function load(){
    const data = await api('/users');
    const tbody = $('#tbody');
    tbody.innerHTML = '';
    data.users.forEach(u=>{
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${u.username}</td><td>${u.chroot_path}</td><td>${u.enabled?'yes':'no'}</td><td>${u.keys.length}</td>`;
      tbody.appendChild(tr);
    });
  }
  $('#form').addEventListener('submit', async e=>{
    e.preventDefault();
    const username = $('#username').value;
    const chroot = $('#chroot').value;
    await api('/users', 'POST', {username, chroot_path: chroot});
    await load();
  });
  load();
})();