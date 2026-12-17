package main

import (
	"encoding/json"
	"fmt"
	"strings"
	"os"

	"github.com/evcc-io/evcc/util/templates"
	"go.yaml.in/yaml/v4"
)

type out struct {
	Template string         `json:"template"`
	Usage    string         `json:"usage"`
	Products []any          `json:"products"`
	Caps     any       `json:"capabilities"`
	Params   []any          `json:"params"`
	Config   map[string]any `json:"config,omitempty"`
	Error    string         `json:"error,omitempty"`
	Reqs     any            `json:"requirements"`
	Disc     any            `json:"discovery"`
	Sent     map[string]any `json:"sentinels"`
}

func main() {
	var res []out
	for _, t := range templates.ByClass(templates.Meter) {
		_, up := t.ParamByName("usage")
		for _, usage := range up.Choice {
			if usage != "pv" && usage != "battery" && usage != "grid" {
				continue
			}
			vals := map[string]any{"template": t.Template, "usage": usage, "modbus": "tcpip", "host": "HOST"}
			sentinels := map[string]any{}
			next := 987001
			for _, p := range t.Params {
				if p.Required && p.Default == "" && vals[p.Name] == nil {
					switch p.Name {
					case "host", "usage", "modbus":
					default:
						vals[p.Name] = fmt.Sprint(next)
						sentinels[p.Name] = next
						next++
					}
				}
			}
			o := out{Template: t.Template, Usage: usage, Caps: t.Capabilities, Reqs: t.Requirements, Disc: t.Discovery}
			for _, p := range t.Products {
				o.Products = append(o.Products, p)
			}
			for _, p := range t.Params {
				o.Params = append(o.Params, map[string]any{"name": p.Name, "default": p.Default, "required": p.Required, "usages": p.Usages, "description": p.Description, "advanced": p.Advanced, "type": p.Type.String()})
			}
			var b []byte
			var err error
			for i := 0; i < 10; i++ {
				b, _, err = t.RenderResult(templates.Meter, templates.RenderModeInstance, vals)
				if err == nil {
					break
				}
				msg := err.Error()
				if strings.Contains(msg, "invalid key: modbus") || strings.Contains(msg, "invalid key: port") {
					delete(vals, "modbus")
					delete(vals, "port")
					continue
				}
				if i := strings.Index(msg, "missing required `"); i >= 0 {
					rest := msg[i+len("missing required `"):]
					name := rest[:strings.Index(rest, "`")]
					vals[name] = fmt.Sprint(next)
					sentinels[name] = next
					next++
					continue
				}
				break
			}
			if err != nil {
				o.Error = err.Error()
			} else {
				var m map[string]any
				if err := yaml.Unmarshal(b, &m); err != nil {
					o.Error = err.Error()
				}
				o.Config = m
			}
			o.Sent = sentinels
			res = append(res, o)
		}
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", " ")
	if err := enc.Encode(res); err != nil {
		fmt.Fprintln(os.Stderr, err)
	}
}
