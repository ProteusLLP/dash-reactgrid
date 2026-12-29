"""Live Dash server-virtualized grid with acknowledged sparse edits."""
import os
import json
from pathlib import Path
from dash import Dash, Input, Output, html, no_update
from flask import Response, request, abort, stream_with_context
from dash_reactgrid import DashReactGrid
from dash_reactgrid.stateless_virtual import clipboard_response, csv_chunks
from tests.fixtures.sqlite_virtual_backend import VirtualGridStore

PORT=int(os.environ.get("VIRTUAL_RELIABLE_PORT","8063"))
DB=Path(os.environ["VIRTUAL_RELIABLE_DB"])
DATASET="virtual-rows-v1"
SECOND_DATASET="virtual-rows-v2"
SWITCH_ENABLED=os.environ.get("VIRTUAL_RELIABLE_SWITCH_DATASET")=="1"
COLUMNS=[
    {"columnId":"name","title":"Name","type":"text","width":170},
    {"columnId":"value","title":"Value","type":"number","width":100},
]
store=VirtualGridStore(DB,DATASET,COLUMNS)
store.seed_once([[f"Row {i}",i] for i in range(1000)],[f"r{i}" for i in range(1000)])
second_store=VirtualGridStore(DB,SECOND_DATASET,COLUMNS)
second_store.seed_once([[f"Replacement {i}",i] for i in range(1000)],
                       [f"r{i}" for i in range(1000)])

def dataset_store(dataset_id):
    return {DATASET:store,SECOND_DATASET:second_store}.get(dataset_id)
WITHHOLD_ACK=os.environ.get("VIRTUAL_RELIABLE_DROP_ACK")=="1"
withheld=set()
MANUAL_ACK=os.environ.get("VIRTUAL_RELIABLE_MANUAL_ACK")=="1"
acks={}

app=Dash(__name__)

def layout():
    grid = DashReactGrid(
            id="grid",columns=COLUMNS,data=[],rowIds=[],
            virtualRowCount=store.row_count(),
            virtualDatasetId=DATASET,
            virtualRowHeight=25,virtualWindowSize=100,
            virtualViewportHeight=420,
            transmitSparseEdits=True,editDatasetId=DATASET,
            virtualExportUrl="/export.csv",
            persisted_props=["columns"],
        )
    if os.environ.get("VIRTUAL_RELIABLE_START_HIDDEN")=="1":
        grid = html.Details([html.Summary("Show virtual grid"),grid],
                            id="virtual-grid-panel")
    return html.Div([
        grid,
        html.Button("Switch dataset",id="switch-dataset",n_clicks=0) if SWITCH_ENABLED else html.Div(),
        html.Div(id="commit-status"),
        html.Button("Release ACK",id="release-ack",n_clicks=0),
        html.Button("Repeat ACK",id="repeat-ack",n_clicks=0),
        html.Div(id="ack-status"),
        html.Div(id="viewport-status"),
        html.Div(id="range-status"),
    ])
app.layout=layout

@app.callback(Output("grid","virtualData"),Output("viewport-status","children"),
              Input("grid","virtualRequest"),prevent_initial_call=True)
def fetch_window(request):
    start,end=request["start"],request["end"]
    selected=dataset_store(request["datasetId"])
    if selected is None:
        return {"datasetId":request["datasetId"],"requestId":request["requestId"],
                "start":start,"error":"Dataset mismatch"}, "Invalid dataset"
    window=selected.read_range(start,end)
    return {
        "datasetId":request["datasetId"],"requestId":request["requestId"],"start":start,
        **window,
    }, f"Fetched {start}:{end}"

@app.callback(Output("grid","virtualRangeData"),Output("range-status","children"),
              Input("grid","virtualRangeRequest"),prevent_initial_call=True)
def copy_range(request):
    if not request:
        raise ValueError("Missing clipboard request")
    identity={key:request[key] for key in
              ("datasetId","requestId","start","end","columnStart","columnEnd","columnIds")}
    if request["datasetId"]!=DATASET:
        return {**identity,"error":"Dataset mismatch"}, "Copy request rejected: dataset"
    try:
        response=clipboard_response(
            request,dataset_id=DATASET,row_count=store.row_count(),
            columns=COLUMNS,fetch_rows=store.read_range)
        return response, f"Copy prepared {request['start']}:{request['end']}"
    except ValueError as error:
        return {**identity,"error":str(error)}, "Copy error: "+str(error)

@app.server.route("/export.csv")
def download_csv():
    # This test endpoint has no authentication. Production applications must
    # authorise the requesting user and dataset before streaming records.
    try:
        if request.args.get("datasetId")!=DATASET:abort(403)
        bounds=[int(request.args[n]) for n in
                ("start","end","columnStart","columnEnd")]
        names=json.loads(request.args["columnIds"])
        stream=csv_chunks(
            start=bounds[0],end=bounds[1],
            column_start=bounds[2],column_end=bounds[3],
            row_count=store.row_count(),columns=COLUMNS,
            fetch_rows=store.read_range,column_ids=names)
        return Response(stream_with_context(stream),mimetype="text/csv",
                        headers={"Content-Disposition":
                                 "attachment; filename=selected-grid-rows.csv"})
    except (ValueError,KeyError):
        abort(400)

@app.callback(Output("grid","editAck"),Output("commit-status","children"),
              Input("grid","edits"),prevent_initial_call=True)
def persist(batch):
    selected=dataset_store(batch.get("datasetId"))
    if selected is None:
        return {"datasetId":batch.get("datasetId"),"streamId":batch.get("streamId"),
                "seq":batch.get("seq"),"status":"conflict",
                "message":"Unknown dataset"}, "Rejected dataset"
    result=selected.apply(batch)
    if MANUAL_ACK:
        acks[batch["seq"]]=result
        return no_update,f"Stored without ACK: {batch['seq']}"
    if WITHHOLD_ACK and result["status"]=="ok" and not withheld:
        withheld.add((batch["streamId"],batch["seq"]))
        return no_update,f"Stored without ACK: {batch['seq']}"
    return result,f"Committed: {batch['seq']} / {result['status']}"

if MANUAL_ACK:
    @app.callback(Output("grid","editAck",allow_duplicate=True),
                  Output("ack-status","children"),
                  Input("release-ack","n_clicks"),Input("repeat-ack","n_clicks"),
                  prevent_initial_call=True)
    def release_ack(released,repeated):
        ack=acks.get(released)
        if ack is None:
            return no_update,"ACK unavailable"
        # Change an ignored field so repeated ACKs reach the React effect.
        return {**ack,"testDelivery":f"{released}:{repeated}"}, f"ACK {released}:{repeated}"

if SWITCH_ENABLED:
    @app.callback(Output("grid","virtualDatasetId"),Output("grid","editDatasetId"),
                  Input("switch-dataset","n_clicks"),prevent_initial_call=True)
    def switch_dataset(clicks):
        selected=SECOND_DATASET if clicks % 2 else DATASET
        return selected,selected

if __name__=="__main__":
    app.run(host="127.0.0.1",port=PORT,debug=False)
