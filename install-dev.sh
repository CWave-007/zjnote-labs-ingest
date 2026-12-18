#!/bin/sh
# 源码模式：先装同级目录里的依赖仓（存在才装），再装本仓。
set -e
cd "$(dirname "$0")"
if [ -d "../labs-core" ]; then pip install -e "../labs-core"; fi
if [ -d "../labs-llm" ]; then pip install -e "../labs-llm"; fi
if [ -d "../labs-reading" ]; then pip install -e "../labs-reading"; fi
if [ -d "../labs-rag" ]; then pip install -e "../labs-rag"; fi
if [ -d "../labs-taxonomy" ]; then pip install -e "../labs-taxonomy"; fi
if [ -d "../labs-survey" ]; then pip install -e "../labs-survey"; fi
if [ -d "../labs-bibverify" ]; then pip install -e "../labs-bibverify"; fi
pip install -e .
