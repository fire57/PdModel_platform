const fieldBox = document.querySelector("#fields");
const form = document.querySelector("#application");
const submit = document.querySelector("#submit");
const byId = id => document.getElementById(id);
const months = [1, 2, 3, 4, 5, 6];
const groups = [
  ["Клиент", [["LIMIT_BAL","Кредитный лимит",1],["AGE","Возраст",18,100],
    ["SEX","Пол (код)",1,2],["EDUCATION","Образование (код)",0,6],
    ["MARRIAGE","Семейное положение (код)",0,3]]],
  ["Статус платежа · от недавнего к раннему", ["PAY_0","PAY_2","PAY_3","PAY_4","PAY_5","PAY_6"].map((k,i)=>[k,"Месяц "+(i+1),-2,9])],
  ["Сумма счёта", months.map(i=>["BILL_AMT"+i,"Месяц "+i])],
  ["Внесённый платёж", months.map(i=>["PAY_AMT"+i,"Месяц "+i,0])]
];
let example;
for(const [heading, fields] of groups) {
  const set = document.createElement("fieldset");
  const legend = document.createElement("legend");
  legend.textContent = heading;
  const grid = document.createElement("div"); grid.className = "grid";
  for(const [key,title,min,max] of fields) {
    const label = document.createElement("label"); label.textContent = title;
    const input = document.createElement("input");
    input.name = key; input.type = "number"; input.required = true;
    input.step = /^BILL|^PAY_AMT|LIMIT/.test(key) ? "any" : "1";
    if(min!==undefined) input.min = min;
    if(max!==undefined) input.max = max;
    label.append(input); grid.append(label);
  }
  set.append(legend,grid); fieldBox.append(set);
}
function reset() {
  for(const [key,value] of Object.entries(example || {})) form.elements[key].value=value;
}
byId("reset").addEventListener("click",reset);
const percent = value => (100*value).toLocaleString("ru-RU",{maximumFractionDigits:2})+" %";
form.addEventListener("submit",async event=>{
  event.preventDefault(); submit.disabled=true; byId("error").textContent="";
  const inputs = Object.fromEntries([...new FormData(form)].map(([k,v])=>[k,Number(v)]));
  const headers = {"Content-Type":"application/json"};
  if(byId("experiment").value) headers["X-Experiment-Key"]=byId("experiment").value;
  try {
    const response=await fetch("/predict",{method:"POST",headers,body:JSON.stringify(inputs)});
    if(!response.ok) throw Error("Ошибка запроса, HTTP "+response.status);
    const r=await response.json();
    byId("score").textContent=percent(r.default_probability);
    byId("decision").textContent=r.default_prediction ? "Класс 1 · повышенный риск" : "Класс 0 · риск ниже порога";
    byId("version").textContent=r.model_version; byId("threshold").textContent=percent(r.threshold);
    byId("bar").style.width=(100*r.default_probability)+"%";
    byId("marker").hidden=false; byId("marker").style.left=(100*r.threshold)+"%";
  } catch(error) {byId("error").textContent=error.message;}
  finally {submit.disabled=false;}
});
(async()=>{
  try {
    const res=await fetch("/example.json"); example=await res.json(); reset(); submit.disabled=false;
    const ready=await fetch("/ready");
    byId("connection").textContent=ready.ok?"API доступен":"API недоступен";
  } catch {byId("connection").textContent="Ошибка подключения";}
})();
