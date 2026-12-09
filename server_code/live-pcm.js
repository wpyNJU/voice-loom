class LoomPCM extends AudioWorkletProcessor {
  constructor(){super();this.buf=new Int16Array(640);this.n=0;this.level=0;this.phase=0;this.sum=0;this.count=0;}
  process(inputs){
    const input=inputs[0]?.[0];
    if(!input)return true;
    for(const value of input){
      this.sum+=value;this.count++;this.phase+=16000;
      if(this.phase<sampleRate)continue;
      this.phase-=sampleRate;
      const v=Math.max(-1,Math.min(1,this.sum/this.count));this.sum=0;this.count=0;
      this.buf[this.n++]=Math.round(v*32767);this.level+=v*v;
      if(this.n===640){
        this.port.postMessage({pcm:this.buf.buffer,speaking:this.level/640>0.00035},[this.buf.buffer]);
        this.buf=new Int16Array(640);this.n=0;this.level=0;
      }
    }
    return true;
  }
}
registerProcessor("loom-pcm",LoomPCM);
