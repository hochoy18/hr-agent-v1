# NOTICE — 简历语料的来源与许可

## 上游模板:ResumeCollection

本金标准集里所有**简历形态**的内容,派生自开源仓库:

- 项目:ResumeCollection(简历模板集合)
- 地址:https://github.com/mmmlllnnn/ResumeCollection
- 许可:MIT License
- 版权:Copyright (c) 2024 mln

上游以 MIT 许可分发,原文如下:

```
MIT License

Copyright (c) 2024 mln

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 派生与虚构化(PII 政策)

- 本目录下的简历类用例(`g1_*` PDF、`g2_*` 扫描件渲染文本、`g4_*` docx、`g3_*` txt 正文)
  **全部为虚构内容**:姓名、学校、公司、电话、邮箱、籍贯等均为占位符
  (例:林可 / 华东理工大学 / `138-0000-0000` / `…@example.com`),不对应任何真实个人。
- **绝不使用** `backend/uploads/` 目录下的任何真实简历作为语料来源或抄写蓝本
  (`tools/build_cases.py` 不读取该目录;`extraction_cases.json` 的
  `provenance.pii_policy` 亦声明此点)。生成器只用 ResumeCollection 的模板**结构**
  与自造的虚构文本,以 reportlab / python-docx / 原始字节**重新构造**文件。
- `g5_real_doc.doc` 若经 macOS `textutil` 由模板生成,其正文同样来自上述虚构内容;
  无 `textutil` 时退化为仅含 OLE 魔数的构造桩,不含任何个人信息。

## 用途限定

`cases/` 内的文件是**提取层的验收裁判数据**(设计 v2.2 §8),供 `app/extraction`(M-1)
与旧 `text_utils` 双跑对比使用,不是生产输入、不代表任何真实候选人。
