#!/usr/bin/env python3
"""Unit tests for scripts/export_gtfs.py covering NaPTAN + TransXChange -> GTFS ZIP."""

from __future__ import annotations

import csv
import datetime as dt
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import export_gtfs  # noqa: E402


SAMPLE_NAPTAN_CSV = """\ufeffATCOCode,NaptanCode,CommonName,LocalityName,Indicator,Street,Latitude,Longitude,Status,StopType
680000101,6800101,Stance 3,Dumfries,at,Whitesands,55.069123,-3.613456,active,BCS
680000102,6800102,Hospital,Cargenbridge,at,Garroch Loaning,55.061901,-3.643102,,BCT
680000201,6800201,High Street,Annan,opp Bank of Scotland,High Street,54.987111,-3.259822,active,BCT
680000301,6800301,Unused Stop,Moffat,adj,High Street,55.333000,-3.442000,active,BCT
680000999,6800999,Old Closed Stop,Annan,adj,High Street,54.986000,-3.258000,inactive,BCT
680000888,6800888,Dumfries Rail Station,Dumfries,,Station Road,55.074800,-3.606100,active,RLY
"""

# TXC 2.1 with NOC, WaitTime dwell, post-midnight trip, ServicedOrganisation school holidays,
# BankHolidayOperation, SpecialDaysOperation, Activity pickup/setDown, and RouteSections Track
TXC_GTFS_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<TransXChange xmlns="http://www.transxchange.org.uk/" SchemaVersion="2.1">
  <StopPoints>
    <AnnotatedStopPointRef>
      <StopPointRef>680000101</StopPointRef>
      <CommonName>Whitesands</CommonName>
      <LocalityName>Dumfries</LocalityName>
    </AnnotatedStopPointRef>
    <AnnotatedStopPointRef>
      <StopPointRef>680000201</StopPointRef>
      <CommonName>High Street</CommonName>
      <LocalityName>Annan</LocalityName>
    </AnnotatedStopPointRef>
    <AnnotatedStopPointRef>
      <StopPointRef>090012345</StopPointRef>
      <CommonName>Bus Station</CommonName>
      <LocalityName>Carlisle</LocalityName>
      <Location>
        <Latitude>54.8925</Latitude>
        <Longitude>-2.9329</Longitude>
      </Location>
    </AnnotatedStopPointRef>
  </StopPoints>
  <RouteSections>
    <RouteSection id="RS1">
      <RouteLink id="RL1">
        <From><StopPointRef>680000101</StopPointRef></From>
        <To><StopPointRef>680000201</StopPointRef></To>
        <Track>
          <Mapping>
            <Location><Latitude>55.069123</Latitude><Longitude>-3.613456</Longitude></Location>
            <Location><Latitude>55.030000</Latitude><Longitude>-3.430000</Longitude></Location>
            <Location><Latitude>54.987111</Latitude><Longitude>-3.259822</Longitude></Location>
          </Mapping>
        </Track>
      </RouteLink>
      <RouteLink id="RL2">
        <From><StopPointRef>680000201</StopPointRef></From>
        <To><StopPointRef>090012345</StopPointRef></To>
        <Track>
          <Mapping>
            <Location><Latitude>54.987111</Latitude><Longitude>-3.259822</Longitude></Location>
            <Location><Latitude>54.892500</Latitude><Longitude>-2.932900</Longitude></Location>
          </Mapping>
        </Track>
      </RouteLink>
    </RouteSection>
  </RouteSections>
  <JourneyPatternSections>
    <JourneyPatternSection id="JPS1">
      <JourneyPatternTimingLink id="TL1">
        <From>
          <StopPointRef>680000101</StopPointRef>
          <Activity>pickUp</Activity>
        </From>
        <To>
          <StopPointRef>680000201</StopPointRef>
          <WaitTime>PT2M</WaitTime>
        </To>
        <RouteLinkRef>RL1</RouteLinkRef>
        <RunTime>PT35M</RunTime>
      </JourneyPatternTimingLink>
      <JourneyPatternTimingLink id="TL2">
        <From><StopPointRef>680000201</StopPointRef></From>
        <To>
          <StopPointRef>090012345</StopPointRef>
          <Activity>setDown</Activity>
        </To>
        <RouteLinkRef>RL2</RouteLinkRef>
        <RunTime>PT1H5M30S</RunTime>
      </JourneyPatternTimingLink>
    </JourneyPatternSection>
  </JourneyPatternSections>
  <ServicedOrganisations>
    <ServicedOrganisation>
      <OrganisationCode>DG_SCH</OrganisationCode>
      <Holidays>
        <DateRange>
          <StartDate>2026-12-21</StartDate>
          <EndDate>2026-12-24</EndDate>
        </DateRange>
      </Holidays>
    </ServicedOrganisation>
  </ServicedOrganisations>
  <Operators>
    <Operator id="OP1">
      <NationalOperatorCode>SWST</NationalOperatorCode>
      <TradingName>Stagecoach West Scotland</TradingName>
    </Operator>
  </Operators>
  <Services>
    <Service>
      <ServiceCode>SC79</ServiceCode>
      <Lines>
        <Line id="L79"><LineName>79</LineName></Line>
      </Lines>
      <OperatingPeriod>
        <StartDate>2026-11-01</StartDate>
        <EndDate>2027-03-31</EndDate>
      </OperatingPeriod>
      <OperatingProfile>
        <RegularDayType>
          <DaysOfWeek><MondayToFriday/></DaysOfWeek>
        </RegularDayType>
        <BankHolidayOperation>
          <DaysOfNonOperation><ChristmasDay/><BoxingDay/></DaysOfNonOperation>
        </BankHolidayOperation>
      </OperatingProfile>
      <RegisteredOperatorRef>OP1</RegisteredOperatorRef>
      <Description>Dumfries - Annan - Carlisle</Description>
      <StandardService>
        <Origin>Dumfries</Origin>
        <Destination>Carlisle</Destination>
        <JourneyPattern id="JP_OUT">
          <Direction>outbound</Direction>
          <DestinationDisplay>Carlisle Bus Station</DestinationDisplay>
          <JourneyPatternSectionRefs>JPS1</JourneyPatternSectionRefs>
        </JourneyPattern>
      </StandardService>
    </Service>
  </Services>
  <VehicleJourneys>
    <VehicleJourney>
      <VehicleJourneyCode>VJ1</VehicleJourneyCode>
      <ServiceRef>SC79</ServiceRef>
      <LineRef>L79</LineRef>
      <JourneyPatternRef>JP_OUT</JourneyPatternRef>
      <DepartureTime>23:10:00</DepartureTime>
    </VehicleJourney>
    <VehicleJourney>
      <OperatingProfile>
        <RegularDayType>
          <DaysOfWeek><MondayToFriday/></DaysOfWeek>
        </RegularDayType>
        <ServicedOrganisationDayType>
          <DaysOfOperation>
            <WorkingDays><ServicedOrganisationRef>DG_SCH</ServicedOrganisationRef></WorkingDays>
          </DaysOfOperation>
        </ServicedOrganisationDayType>
        <SpecialDaysOperation>
          <DaysOfNonOperation>
            <DateRange>
              <StartDate>2026-12-18</StartDate>
              <EndDate>2026-12-18</EndDate>
            </DateRange>
          </DaysOfNonOperation>
        </SpecialDaysOperation>
      </OperatingProfile>
      <VehicleJourneyCode>VJ2</VehicleJourneyCode>
      <VehicleJourneyRef>VJ1</VehicleJourneyRef>
      <DepartureTime>15:20:00</DepartureTime>
      <VehicleJourneyTimingLink>
        <JourneyPatternTimingLinkRef>TL1</JourneyPatternTimingLinkRef>
        <RunTime>PT40M</RunTime>
      </VehicleJourneyTimingLink>
    </VehicleJourney>
  </VehicleJourneys>
</TransXChange>
"""

TXC_NON_DG_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<txc:TransXChange xmlns:txc="http://www.transxchange.org.uk/v2.4" SchemaVersion="2.4">
  <txc:StopPoints>
    <txc:AnnotatedStopPointRef>
      <txc:StopPointRef>670000123</txc:StopPointRef>
      <txc:CommonName>Inverness Bus Station</txc:CommonName>
    </txc:AnnotatedStopPointRef>
  </txc:StopPoints>
</txc:TransXChange>
"""


def _read_zip_csv(zip_path: Path, member: str) -> list[dict[str, str]]:
    with zipfile.ZipFile(zip_path, "r") as zf:
        text = zf.read(member).decode("utf-8")
    return list(csv.DictReader(io.StringIO(text)))


class TestExportGtfs(unittest.TestCase):
    def test_osgb36_to_wgs84_dumfries(self) -> None:
        # Dumfries Whitesands approx NX 97000 76000 -> ~55.0674, -3.6143
        coords = export_gtfs.osgb36_to_wgs84(297000.0, 576000.0)
        self.assertIsNotNone(coords)
        assert coords is not None
        lat, lon = coords
        self.assertAlmostEqual(lat, 55.0674, places=3)
        self.assertAlmostEqual(lon, -3.6143, places=3)

    def test_format_gtfs_time_past_midnight(self) -> None:
        self.assertEqual(export_gtfs.format_gtfs_time(8 * 3600 + 5 * 60), "08:05:00")
        self.assertEqual(export_gtfs.format_gtfs_time(24 * 3600 + 15 * 60 + 30), "24:15:30")
        self.assertEqual(export_gtfs.format_gtfs_time(25 * 3600 + 5 * 60), "25:05:00")

    def test_scottish_bank_holidays(self) -> None:
        dates = export_gtfs.resolve_bank_holiday_dates(
            ["ScottishBankHolidays"],
            dt.date(2026, 1, 1),
            dt.date(2026, 12, 31),
        )
        # 2026: Jan 1 (Thu), Jan 2 (Fri), Good Friday Apr 3, May Day May 4,
        # Spring Bank May 25, Scottish Summer Aug 3, Christmas Dec 25 (Fri), Boxing Dec 26 (Sat -> sub Mon Dec 28)
        self.assertIn(dt.date(2026, 1, 1), dates)
        self.assertIn(dt.date(2026, 1, 2), dates)
        self.assertIn(dt.date(2026, 4, 3), dates)
        self.assertIn(dt.date(2026, 5, 4), dates)
        self.assertIn(dt.date(2026, 5, 25), dates)
        self.assertIn(dt.date(2026, 8, 3), dates)
        self.assertIn(dt.date(2026, 12, 25), dates)
        self.assertIn(dt.date(2026, 12, 28), dates)

    def test_end_to_end_gtfs_export_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            naptan_path = tmp_path / "naptan.csv"
            naptan_path.write_text(SAMPLE_NAPTAN_CSV, encoding="utf-8")

            tnds_zip = tmp_path / "S.zip"
            with zipfile.ZipFile(tnds_zip, "w") as zf:
                zf.writestr("route79.xml", TXC_GTFS_XML)
                zf.writestr("inverness.xml", TXC_NON_DG_XML)

            out_zip = tmp_path / "dg-gtfs.zip"
            exit_code = export_gtfs.main(
                [
                    "--local-naptan",
                    str(naptan_path),
                    "--local-tnds",
                    str(tnds_zip),
                    "--output",
                    str(out_zip),
                    "--reference-date",
                    "2026-12-01",
                ]
            )
            self.assertEqual(exit_code, 0)
            self.assertTrue(out_zip.exists())
            self.assertEqual(export_gtfs.validate_gtfs_zip(out_zip), [])

            agencies = _read_zip_csv(out_zip, "agency.txt")
            stops = _read_zip_csv(out_zip, "stops.txt")
            routes = _read_zip_csv(out_zip, "routes.txt")
            calendars = _read_zip_csv(out_zip, "calendar.txt")
            cal_dates = _read_zip_csv(out_zip, "calendar_dates.txt")
            trips = _read_zip_csv(out_zip, "trips.txt")
            stop_times = _read_zip_csv(out_zip, "stop_times.txt")
            shapes = _read_zip_csv(out_zip, "shapes.txt")

            # Agency uses NationalOperatorCode
            self.assertEqual(len(agencies), 1)
            self.assertEqual(agencies[0]["agency_id"], "SWST")
            self.assertEqual(agencies[0]["agency_name"], "Stagecoach West Scotland")
            self.assertEqual(agencies[0]["agency_timezone"], "Europe/London")

            # Served stops only by default: 680000101, 680000201, plus cross-border Carlisle 090012345
            stop_ids = {s["stop_id"] for s in stops}
            self.assertEqual(stop_ids, {"680000101", "680000201", "090012345"})
            self.assertNotIn("680000301", stop_ids)  # unserved stop omitted by default

            # Route metadata
            self.assertEqual(len(routes), 1)
            self.assertEqual(routes[0]["agency_id"], "SWST")
            self.assertEqual(routes[0]["route_short_name"], "79")
            self.assertEqual(routes[0]["route_long_name"], "Dumfries - Annan - Carlisle")
            self.assertEqual(routes[0]["route_type"], "3")

            # 2 distinct calendars (regular vs school-days + special non-op date)
            self.assertEqual(len(calendars), 2)
            for cal in calendars:
                self.assertEqual(cal["start_date"], "20261201")
                self.assertEqual(cal["end_date"], "20270331")
                self.assertEqual(cal["monday"], "1")
                self.assertEqual(cal["saturday"], "0")

            # Calendar exceptions include Christmas Day (2026-12-25 Fri), school holiday (2026-12-21..24),
            # and special non-op date (2026-12-18)
            removed_by_cal: dict[str, set[str]] = {}
            for cd in cal_dates:
                self.assertEqual(cd["exception_type"], "2")
                removed_by_cal.setdefault(cd["service_id"], set()).add(cd["date"])
            all_removed = set().union(*removed_by_cal.values())
            self.assertIn("20261225", all_removed)
            self.assertIn("20261221", all_removed)
            self.assertIn("20261218", all_removed)

            # 2 trips, both referencing valid shape_id
            self.assertEqual(len(trips), 2)
            self.assertEqual(len(shapes), 4)  # 4 deduplicated polyline points
            for trip in trips:
                self.assertEqual(trip["direction_id"], "0")
                self.assertEqual(trip["trip_headsign"], "Carlisle Bus Station")
                self.assertTrue(trip["shape_id"].startswith("SHP_"))

            # Verify post-midnight trip (23:10 -> 23:45/23:47 -> 24:52:30) and pickup/drop_off types
            st_by_trip: dict[str, list[dict[str, str]]] = {}
            for st in stop_times:
                st_by_trip.setdefault(st["trip_id"], []).append(st)

            late_trip_sts = next(
                sts for sts in st_by_trip.values() if sts[0]["departure_time"] == "23:10:00"
            )
            self.assertEqual(
                [(s["stop_id"], s["arrival_time"], s["departure_time"], s["stop_sequence"]) for s in late_trip_sts],
                [
                    ("680000101", "23:10:00", "23:10:00", "1"),
                    ("680000201", "23:45:00", "23:47:00", "2"),
                    ("090012345", "24:52:30", "24:52:30", "3"),
                ],
            )
            self.assertEqual((late_trip_sts[0]["pickup_type"], late_trip_sts[0]["drop_off_type"]), ("0", "1"))
            self.assertEqual((late_trip_sts[2]["pickup_type"], late_trip_sts[2]["drop_off_type"]), ("1", "0"))

    def test_frequency_osgb36_dedup_and_unserved_stops(self) -> None:
        freq_xml = b"""<?xml version="1.0" encoding="utf-8"?>
<TransXChange xmlns="http://www.transxchange.org.uk/" SchemaVersion="2.4">
  <StopPoints>
    <AnnotatedStopPointRef>
      <StopPointRef>680000101</StopPointRef>
      <CommonName>Whitesands</CommonName>
    </AnnotatedStopPointRef>
    <AnnotatedStopPointRef>
      <StopPointRef>690000999</StopPointRef>
      <CommonName>OSGB Cross Border Stop</CommonName>
      <Location>
        <Easting>297000</Easting>
        <Northing>576000</Northing>
      </Location>
    </AnnotatedStopPointRef>
    <AnnotatedStopPointRef>
      <StopPointRef>690000000</StopPointRef>
      <CommonName>Unmappable Stop Without Coords</CommonName>
    </AnnotatedStopPointRef>
  </StopPoints>
  <JourneyPatternSections>
    <JourneyPatternSection id="JPS_F">
      <JourneyPatternTimingLink id="TL_F1">
        <From><StopPointRef>680000101</StopPointRef></From>
        <To><StopPointRef>690000000</StopPointRef></To>
        <RunTime>PT5M</RunTime>
      </JourneyPatternTimingLink>
      <JourneyPatternTimingLink id="TL_F2">
        <From><StopPointRef>690000000</StopPointRef></From>
        <To><StopPointRef>690000999</StopPointRef></To>
        <RunTime>PT10M</RunTime>
      </JourneyPatternTimingLink>
    </JourneyPatternSection>
  </JourneyPatternSections>
  <Operators>
    <Operator id="OP_H">
      <OperatorShortName>Houstons Coaches</OperatorShortName>
    </Operator>
  </Operators>
  <Services>
    <Service>
      <ServiceCode>SCD3</ServiceCode>
      <Lines><Line id="LD3"><LineName>D3</LineName></Line></Lines>
      <OperatingProfile>
        <RegularDayType><DaysOfWeek><Saturday/></DaysOfWeek></RegularDayType>
      </OperatingProfile>
      <RegisteredOperatorRef>OP_H</RegisteredOperatorRef>
      <StandardService>
        <Origin>Dumfries</Origin>
        <Destination>Border</Destination>
        <JourneyPattern id="JP_F">
          <Direction>inbound</Direction>
          <JourneyPatternSectionRefs>JPS_F</JourneyPatternSectionRefs>
        </JourneyPattern>
      </StandardService>
    </Service>
  </Services>
  <VehicleJourneys>
    <VehicleJourney>
      <VehicleJourneyCode>VJF1</VehicleJourneyCode>
      <ServiceRef>SCD3</ServiceRef>
      <LineRef>LD3</LineRef>
      <JourneyPatternRef>JP_F</JourneyPatternRef>
      <DepartureTime>10:00:00</DepartureTime>
      <Frequency>
        <EndTime>10:40:00</EndTime>
        <Interval><ScheduledFrequency>PT20M</ScheduledFrequency></Interval>
      </Frequency>
    </VehicleJourney>
  </VehicleJourneys>
</TransXChange>
"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            naptan_path = tmp_path / "naptan.csv"
            naptan_path.write_text(SAMPLE_NAPTAN_CSV, encoding="utf-8")

            tnds_zip = tmp_path / "S.zip"
            with zipfile.ZipFile(tnds_zip, "w") as zf:
                # Include identical XML twice to verify deduplication
                zf.writestr("d3_a.xml", freq_xml)
                zf.writestr("d3_b.xml", freq_xml)

            out_zip = tmp_path / "dg-gtfs.zip"
            exit_code = export_gtfs.main(
                [
                    "--local-naptan",
                    str(naptan_path),
                    "--local-tnds",
                    str(tnds_zip),
                    "--output",
                    str(out_zip),
                    "--reference-date",
                    "2026-12-01",
                    "--include-unserved-stops",
                ]
            )
            self.assertEqual(exit_code, 0)
            self.assertEqual(export_gtfs.validate_gtfs_zip(out_zip), [])

            trips = _read_zip_csv(out_zip, "trips.txt")
            stops = _read_zip_csv(out_zip, "stops.txt")
            stop_times = _read_zip_csv(out_zip, "stop_times.txt")

            # 10:00, 10:20, 10:40 -> 3 deduplicated trips (not 6)
            self.assertEqual(len(trips), 3)
            self.assertTrue(all(t["direction_id"] == "1" for t in trips))

            # Unmappable 690000000 omitted, OSGB36 690000999 converted, unserved 680000301 included
            stop_ids = {s["stop_id"] for s in stops}
            self.assertIn("690000999", stop_ids)
            self.assertIn("680000301", stop_ids)
            self.assertNotIn("690000000", stop_ids)

            # Each trip has 2 valid stop_times (680000101 -> 690000999)
            self.assertEqual(len(stop_times), 6)


if __name__ == "__main__":
    unittest.main()
