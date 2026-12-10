"""Declarative adapter for future documented public JSON GET APIs."""
import json
from urllib.parse import urljoin
import httpx
from app.adapters.base import Adapter,public_url
from app.errors import FetchError


def get_path(obj,path):
    if not path or path=='$':
        return obj
    for key in path.removeprefix('$.').split('.'):
        if not isinstance(obj,dict):
            return None
        obj=obj.get(key)
    return obj

class JSONAdapter(Adapter):
    accept='application/json'

    def start_url(self):
        params=self.source.options.get('params',{})
        if not isinstance(params,dict):
            raise FetchError('JSON params must be an object of documented API query parameters')
        return str(httpx.URL(self.source.url).copy_merge_params(params))

    def parse(self,body,base):
        try:
            data=json.loads(body)
        except (ValueError,UnicodeError):
            raise FetchError('Expected JSON, not an HTML page') from None
        options=self.source.options
        fields=options.get('fields')
        if not isinstance(fields,dict) or 'title' not in fields or any(not isinstance(v,str) for v in fields.values()):
            raise FetchError('JSON adapter requires documented field mappings including title')
        rows=get_path(data,options.get('items_path','$'))
        if not isinstance(rows,list) or any(not isinstance(r,dict) for r in rows):
            raise FetchError('JSON items_path does not resolve to a list of objects')
        out=[]
        for raw in rows:
            row={key:get_path(raw,path) for key,path in fields.items()}
            row['raw_payload']=raw
            row['tender_url']=public_url(row.get('tender_url'),base)
            row['status']=row.get('status') or self.source.default_status
            if isinstance(row.get('documents'),list):
                row['documents']=[{**d,'url':public_url(d.get('url'),base)} for d in row['documents'] if isinstance(d,dict)]
            out.append(row)
        next_url=get_path(data,options['next_path']) if options.get('next_path') else None
        if next_url and not isinstance(next_url,str):
            raise FetchError('JSON next_path must yield a URL string or null')
        return out,urljoin(base,next_url) if next_url else None
