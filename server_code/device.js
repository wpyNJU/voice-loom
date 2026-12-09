(() => {
  'use strict';
  const nativeFetch = window.fetch.bind(window);
  const encode = bytes => btoa(String.fromCharCode(...new Uint8Array(bytes)));
  const request = task => new Promise((resolve, reject) => {
    task.onsuccess = () => resolve(task.result);
    task.onerror = () => reject(task.error);
  });

  let pending;
  async function initKey() {
    const open = indexedDB.open('loom-device-v1', 1);
    open.onupgradeneeded = () => open.result.createObjectStore('keys');
    const db = await request(open);
    const read = () => request(db.transaction('keys').objectStore('keys').get('identity'));
    try {
      const saved = await read();
      if (saved) return saved;
      const key = await crypto.subtle.generateKey({name:'ECDSA',namedCurve:'P-256'},false,['sign','verify']);
      // 两个标签页首次同时进入时，共用先写入的设备身份。
      try {
        await new Promise((resolve,reject) => {
          const tx = db.transaction('keys','readwrite');
          tx.objectStore('keys').add(key,'identity');
          tx.oncomplete = resolve;
          tx.onabort = () => reject(tx.error);
        });
        return key;
      } catch (err) {
        const winner = await read();
        if (!winner) throw err;
        return winner;
      }
    } finally { db.close(); }
  }

  function keyPair() {
    if (!pending) pending = initKey().catch(err => {pending=null;throw err;});
    return pending;
  }
  window.loomPublicKey = async () => encode(await crypto.subtle.exportKey('spki',(await keyPair()).publicKey));
  window.fetch = async (input, options = {}) => {
    const url = new URL(input instanceof Request ? input.url : input,location.href);
    if (url.origin !== location.origin || !/^\/(api\/|local\/|health$|login$)/.test(url.pathname)) {
      return nativeFetch(input,options);
    }
    const key = await keyPair();
    const method = (options.method || (input instanceof Request && input.method) || 'GET').toUpperCase();
    const stamp = Math.floor(Date.now()/1000).toString();
    const nonce = crypto.randomUUID();
    const msg = [method,url.pathname+url.search,stamp,nonce].join('\n');
    const signature = await crypto.subtle.sign({name:'ECDSA',hash:'SHA-256'},key.privateKey,new TextEncoder().encode(msg));
    const headers = new Headers(options.headers || (input instanceof Request ? input.headers : {}));
    headers.set('X-Loom-Time',stamp);
    headers.set('X-Loom-Nonce',nonce);
    headers.set('X-Loom-Proof',encode(signature));
    const res = await nativeFetch(input,{...options,headers,credentials:'same-origin'});
    if (res.status === 401 && url.pathname !== '/login') location.replace('/?login');
    return res;
  };
})();
