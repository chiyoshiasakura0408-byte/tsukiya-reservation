function statementPdf(r){
 const c=document.createElement('canvas');c.width=1440;c.height=2037;
 const g=c.getContext('2d'), ink='#182d38',gold='#906b38';
 g.fillStyle='#fff';g.fillRect(0,0,c.width,c.height);
 function write(v,x,y,size=34,width=1180,align='left',color=ink){
  g.fillStyle=color;g.textAlign=align;g.font=size+'px "Hiragino Sans","Yu Gothic","Noto Sans CJK JP",sans-serif';
  g.fillText(String(v).replace(/\s+/g,' '),x,y,width);
 }
 function line(y){g.fillStyle='#b5bfc0';g.fillRect(120,y,1200,2)}
 const date=v=>new Date(v).toLocaleDateString('ja-JP',{timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit'});
 const money=v=>'￥'+v.toLocaleString('ja-JP');
 const name=r.booking_receipt_name?.trim()||r.guest_name.trim();
 write('西天満 つきや',120,155,40,500,'left',gold);
 write('発行日　'+date(Date.now()),1320,145,30,600,'right');
 write('予約番号　#'+r.id,1320,200,30,600,'right');
 write('支 払 明 細 書',720,335,60,960,'center');
 write(name+(/(様|御中)$/.test(name)?'':'　様'),120,495,43);line(528);
 write('下記のとおり、お料理代のお支払いを確認いたしました。',120,625);
 g.fillStyle='#f2f4f3';g.fillRect(120,688,1200,158);
 write('お支払額（税込）',160,783,36);write(money(r.amount),1270,790,64,700,'right');
 const adjusted=r.additional_invoices?.length||r.customer_party_change;
 const method=r.payment_source==='BANK'?'銀行振込':'Square決済';
 const entries=[['ご予約日時',String(r.visit_at).replace('T',' ').slice(0,16)],['ご予約人数',r.party_size+'名'],[adjusted?'初回入金確認日':'入金確認日',date(r.payment_confirmed_at)],[adjusted?'初回支払方法':'支払方法',method]];
 entries.forEach(([key,value],i)=>{write(key,120,955+i*80,32,335,'left',gold);write(value,490,955+i*80,35,815)});
 line(1280);write('内容',120,1350,30);write('数量',930,1350,30,250,'right');write('税込金額',1320,1350,30,330,'right');line(1385);
 const split=r.special_meal_count==null&&!r.customer_party_change&&r.amount%r.party_size===0 && (!r.unit_price||r.unit_price*r.party_size===r.amount);
 write(r.course_name||'お料理代',120,1470,35,630);write(split?r.party_size+'名':'一式',930,1470,34,170,'right');write(money(r.amount),1320,1470,36,350,'right');
 if(split)write('お一人様　'+money(r.amount/r.party_size)+'（税込）',120,1538,29,730);
 line(1595);write('予約時のお料理代の明細です。当日の追加注文は含みません。',120,1680,29);
 write('西天満 つきや',1320,1860,42,700,'right');
 return statementImagePdf(c);
}
// Embed the rendered Japanese page without relying on fonts on the recipient's device.
function statementImagePdf(c){
 const jpeg=Uint8Array.from(atob(c.toDataURL('image/jpeg',0.95).split(',')[1]),ch=>ch.charCodeAt(0));
 const parts=[],offsets=[0];let length=0;
 function add(data){const bytes=typeof data==='string'?new TextEncoder().encode(data):data;parts.push(bytes);length+=bytes.length}
 function obj(n,body){offsets[n]=length;add(n+' 0 obj\n'+body+'\nendobj\n')}
 add('%PDF-1.4\n');
 obj(1,'<< /Type /Catalog /Pages 2 0 R >>');
 obj(2,'<< /Type /Pages /Kids [3 0 R] /Count 1 >>');
 obj(3,'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /XObject << /Img 4 0 R >> >> /Contents 5 0 R >>');
 offsets[4]=length;add('4 0 obj\n<< /Type /XObject /Subtype /Image /Width '+c.width+' /Height '+c.height+' /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length '+jpeg.length+' >>\nstream\n');add(jpeg);add('\nendstream\nendobj\n');
 const ops='q 595 0 0 842 0 0 cm /Img Do Q\n';
 obj(5,'<< /Length '+ops.length+' >>\nstream\n'+ops+'endstream');
 const pos=length;add('xref\n0 6\n0000000000 65535 f \n');
 offsets.slice(1).forEach(o=>add(String(o).padStart(10,'0')+' 00000 n \n'));
 add('trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n'+pos+'\n%%EOF\n');
 return new Blob(parts,{type:'application/pdf'});
}
