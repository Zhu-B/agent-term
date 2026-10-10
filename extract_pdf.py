# -*- coding: utf-8 -*-
import sys
from pypdf import PdfReader

r = PdfReader(r'C:/Users/10601/Desktop/HW1_rev.pdf')
print('pages:', len(r.pages))
total = 0
for i, p in enumerate(r.pages):
    t = p.extract_text() or ''
    total += len(t)
    if i < 2:
        print('--- page', i + 1, 'chars:', len(t), '---')
        print(t[:400])
print('total text chars:', total)
