// paintAurora from upstream exposure/lens.html, MIT. See upstream/LICENSE.
const AURORA=['#d3e8e3','#badde8','#9db7dc','#929ee0','#d3b4d2','#eccbc1'];
function paintAurora(ctx,{width:w,height:h,dpr}){
  const g=ctx.createLinearGradient(0,0,w,h);g.addColorStop(0,AURORA[0]);g.addColorStop(.5,AURORA[1]);g.addColorStop(1,AURORA[5]);ctx.fillStyle=g;ctx.fillRect(0,0,w,h);
  // the same raised colour sheets as the system's own aurora scene
  const ribbon=(o,c1,c2)=>{
    const contour=new Path2D();contour.moveTo(-w*.1,h*(.98+o));contour.bezierCurveTo(w*.13,h*(.39+o),w*.48,h*(.86+o),w*1.1,h*(-.32+o));
    const shape=new Path2D(contour);shape.lineTo(w*1.15,h*1.4);shape.lineTo(-w*.1,h*1.4);shape.closePath();
    const f=ctx.createLinearGradient(w*.05,h*.1,w*.87,h*.92);f.addColorStop(0,c1);f.addColorStop(.48,c2);f.addColorStop(1,AURORA[5]);
    ctx.save();ctx.shadowColor='#38486830';ctx.shadowBlur=27*dpr;ctx.shadowOffsetY=-7*dpr;ctx.fillStyle=f;ctx.fill(shape);ctx.restore();
    ctx.save();ctx.clip(shape);ctx.filter=`blur(${15*dpr}px)`;ctx.strokeStyle='#ffffff45';ctx.lineWidth=37*dpr;ctx.stroke(contour);ctx.filter='none';ctx.strokeStyle='#ffffff25';ctx.lineWidth=1.2*dpr;ctx.stroke(contour);ctx.restore();
  };
  ribbon(-.31,AURORA[1],AURORA[2]);ribbon(-.10,AURORA[2],AURORA[3]);ribbon(.18,AURORA[3],AURORA[4]);ribbon(.44,AURORA[4],AURORA[5]);
  const glow=ctx.createRadialGradient(w*.12,h*.08,0,w*.12,h*.08,w*.85);glow.addColorStop(0,'#ffffff55');glow.addColorStop(1,'#ffffff00');ctx.fillStyle=glow;ctx.fillRect(0,0,w,h);
}
export {paintAurora};
