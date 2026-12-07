"""故障分类模型（历史单机分类器）。

注意：本模块是与模型版本无关的旧分类器，不记录实际执行的模型版本，已不再被业务
接口使用。诊断推断统一走 ``app.engine``：按模型登记的「故障判定规则」构建具体版本
快照（ModelVariantSpec），故障类别、置信度与模型版本严格绑定，支持发布、回退与
在途推断的版本固化。保留本文件仅作规则样例参考。
"""
from typing import Any
FAULT_KW = {"轴承故障":["振动异常","温度骤升","异响","磨损","游隙"],"润滑不良":["粘度下降","铁谱异常","油温过高","泡沫"],"电气故障":["短路","过载","绝缘","跳闸","电弧"],"密封失效":["泄漏","压力下降","密封圈","裂纹"]}
def classify(text:str)->dict[str,Any]:
    tl=text.lower();scores:dict[str,int]={}
    for cat,words in FAULT_KW.items():
        s=sum(1 for w in words if w.lower() in tl)
        if s>0:scores[cat]=s
    if not scores:return{"category":"未知","confidence":0.0}
    t=sum(scores.values());b=max(scores,key=scores.get)
    return{"category":b,"confidence":round(scores[b]/t,3)}
def should_review(c:float,t:float=0.6)->bool:return c<t