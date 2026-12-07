# assets 目录

存放**人工元数据**，用于补充 CI 从文件名推断不出的信息（中文名、作者、授权说明）。

## 命名

必须与 Release 里的资产**完全同名**，只把 `.zip` 换成 `.meta.json`：

```
Release 资产：wenzi-s31-3.30.4.zip
对应 meta：  assets/wenzi-s31-3.30.4.meta.json
```

## 示例

```json
{
  "name": "文子过滤（小结巴音效）",
  "author": "文子",
  "season": "S31",
  "game": "poe1",
  "description": "S31 巫影赛季 V3.30.4 终局版，8 个档位，含小结巴音效",
  "homepage": "https://原作者主页",
  "license": "过滤器版权归文子所有，可转载但拒绝商业买卖；音效版权归小结巴所有，已获授权，不得单独提取他用"
}
```

## 没有 meta 会怎样

索引仍会生成，但：

- `name` 和 `author` 会显示成拼音 id（如 `wenzi`）
- `license` 为空，CI 会输出告警
- `description` 为空，卡片副标题较空

所以**建议每个包都补一个 meta**，尤其是 `license`。
