from ut_water_apportionment import (
    solve,
    compile,
    CompileOptions,
    AccountingGraph,
    FlowMeasurement,
    FlowComponentsTypes,
    InterzoneFlow,
    MeasurementCollection,
    MeasurementSeries,
    SolverInput,
    PathTrxn,
    TrxnPathItem,
    Zone,
    ZoneTypes
)

def example1():

    input = SolverInput(
        beg_date='2000-01-01',
        end_date='2000-01-01',
        accounting_graph=AccountingGraph(
            zones=[
                Zone(id="RIVER", type=ZoneTypes.STREAM),
                Zone(id="SYS", type=ZoneTypes.SYSTEM_GAIN_LOSS),
                Zone(id="USER", type=ZoneTypes.USE),
            ],
            interzone_flows=[
                InterzoneFlow(id="RIVER>USER", from_zone="RIVER", to_zone="USER",
                                flow_measurements=[FlowMeasurement(measurement_id="1")]),
                InterzoneFlow(id="SYS>RIVER", from_zone="SYS", to_zone="RIVER", flow_type=FlowComponentsTypes.FLOW_BALANCE_OF_DESTINATION_ZONE, bidirectional=True),
            ]
        ),
        measurements=MeasurementCollection(beg_date='2000-01-01', end_date='2000-01-01',series=[
            MeasurementSeries(id='1', values=[12])
        ]),
        txns=[
            PathTrxn(id='TRXN_1', priority=1, upper_limit= 3, path=[TrxnPathItem(flow_id='RIVER>USER', expected_values=[3])]),
            PathTrxn(id='TRXN_2', priority=2, upper_limit= 6, path=[TrxnPathItem(flow_id='RIVER>USER', expected_values=[6])]),
            PathTrxn(id='TRXN_3', priority=3, upper_limit=12, path=[TrxnPathItem(flow_id='RIVER>USER', expected_values=[3])]),
            PathTrxn(id='TRXN_4', priority=4, upper_limit= 4, path=[TrxnPathItem(flow_id='RIVER>USER', expected_values=[0])]),
        ]
    )
    code = compile(input)

    with open("experiments/check_generated_code_output.py", "w", encoding="utf-8") as f:
        f.write(str(code))

def write_the_code(input):
    code = compile(input)
    with open("experiments/check_generated_code_output.py", "w", encoding="utf-8") as f:
        f.write(str(code))

def example2():
    from pathlib import Path
    filepath = Path("tests") / "real_problem_files" / "duchesne.json"
    input = SolverInput.from_json(filepath)
    write_the_code(input)

if __name__ == "__main__":
    example2()
