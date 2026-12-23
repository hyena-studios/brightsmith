# Does AI need a data platform? An eval on SEC data

Results page for an eval of three ways to give AI models financial data: raw SEC
data with SQL, governed data behind fixed tools, and governed data with SQL.
200 questions, six models from Anthropic and OpenAI, three runs each.

`index.html` is the whole page, with the data inside it. Open it in a browser or
serve it with GitHub Pages. It loads nothing from other sites.

The aggregated results are in `data/` as CSV. To rebuild the page after changing
them or `template.html`:

```
python3 build.py
```

The governed data was built with [Brightsmith](https://github.com/hyena-studios/brightsmith).
