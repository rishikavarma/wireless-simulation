/*
 * Transparent satellite bent-pipe with 5G-LENA NR NTN.
 *
 *   UE (NR UE)  -- LEO relay --  Base station (ground gNB + TCP app)
 *
 * The satellite is a transparent relay. The gNB and the TCP server are
 * both on the ground base station.
 *
 * Setup is one JSON file: config/config.json
 *
 * Layout:
 *   config/  ue/  bs/  topology/  metrics/  common/
 */

#include "bs/bs-echo-server.h"
#include "metrics/radio-telemetry.h"
#include "metrics/direct-traffic.h"
#include "common/ntn-helpers.h"
#include "common/sim-config.h"
#include "metrics/metrics-report.h"
#include "topology/bent-pipe-channel.h"
#include "topology/mobility.h"
#include "topology/relay-handover.h"
#include "topology/nr-ntn-feeder.h"
#include "ue/ue-tcp-client.h"

#include "ns3/core-module.h"
#include "ns3/network-module.h"
#include "ns3/nr-gnb-phy.h"
#include "ns3/nr-spectrum-phy.h"

#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>

using namespace ns3;

NS_LOG_COMPONENT_DEFINE("SatBsHandset");

/** Load one config, install ground/relay mobility and the NR/TCP path, run applications and metric
 * sampling, then write outcomes and return the application success status.
 */
int
main(int argc, char* argv[])
{
    std::string configPath = "scratch/sat-bs-handset/config/config.json";

    CommandLine cmd(__FILE__);
    cmd.AddValue("config", "Run config JSON", configPath);
    cmd.Parse(argc, argv);

    const ScenarioConfig sim = LoadScenarioConfig(configPath);
    const MetricOutputPaths traces = PrepareMetricOutput(sim.outputPrefix);
    const UeWorkloadConfig& cfg = sim.workload;

    const Time trafficStart = Seconds(sim.warmUp);
    const Time trafficStop = Seconds(sim.simTime - sim.appDrain);
    const Time recordStart = trafficStart + Seconds(sim.measureStart);
    const Time recordEnd = trafficStop - Seconds(sim.measureEnd);
    const Time simStop = Seconds(sim.simTime);
    const Time antennaPeriod = MilliSeconds(sim.antennaUpdateMs);

    NodeContainer satellites;
    satellites.Create(sim.satelliteCount);
    for (uint32_t i = 0; i < sim.satelliteCount; ++i)
    {
        InstallSatelliteMobility(satellites.Get(i), sim.satAltitudeKm,
                                 sim.satInclinationDeg, antennaPeriod,
                                 -static_cast<double>(i)*sim.satelliteSpacingDeg);
    }
    auto satellite = CreateObject<Node>();
    auto selected = CreateObject<SelectedRelayMobility>();
    selected->Select(satellites.Get(0)->GetObject<MobilityModel>());
    satellite->AggregateObject(selected);
    auto baseStation = CreateObject<Node>();
    auto ue = CreateObject<Node>();
    InstallBaseStationMobility(baseStation,
                               satellite,
                               25.0,
                               sim.bsNorthOffsetKm,
                               sim.bsEastOffsetKm);
    InstallUeMobility(ue, baseStation, sim.ueDistanceM, sim.receiverMobility, sim.ueSpeedMps);

    NodeContainer background, backgroundRelays;
    background.Create(sim.backgroundCount);
    for(uint32_t i=0;i<background.GetN();++i) {
        InstallUeMobility(background.Get(i),baseStation,sim.ueDistanceM+sim.backgroundDistanceM+10*i,false,0);
        backgroundRelays.Add(satellites.Get(sim.backgroundRelay));
    }
    ApplyTcpVariant(cfg.tcpVariant);

    NrFeederResult nr = InstallNrNtnBentPipe(ue,
                                             baseStation,
                                             satellite,
                                             sim, background, backgroundRelays);

    auto handover = CreateObject<RelayHandover>();
    handover->Configure(satellites, selected, baseStation->GetObject<MobilityModel>(),
                        ue->GetObject<MobilityModel>(), nr.visibility, sim);
    if (sim.handoverEnabled) handover->Start();
    std::cout << "config relay satellites=" << sim.satelliteCount
              << " handoverEnabled=" << sim.handoverEnabled
              << " spacingDeg=" << sim.satelliteSpacingDeg << '\n';

    Ptr<BsEchoServer> bsApp = CreateObject<BsEchoServer>();
    bsApp->Setup(sim.serverPort, cfg.computeDelayUs, sim.transport == "udp");
    baseStation->AddApplication(bsApp);
    bsApp->SetStartTime(Seconds(0.0));
    bsApp->SetStopTime(simStop);

    Ptr<UeTcpClient> ueApp = CreateObject<UeTcpClient>();
    ueApp->Setup(nr.bsAddr, sim.serverPort, cfg);
    if(sim.directWorkload.empty()) ueApp->SetTcpTrace(traces.tcpCsv);
    ueApp->SetRecordWindow(recordStart, recordEnd);
    nr.phyMetrics->SetRecordWindow(recordStart, recordEnd);
    nr.phyMetrics->OpenSinrTraces(traces.sinrDlCsv, traces.sinrUlCsv);
    ue->AddApplication(ueApp);
    if(sim.directWorkload.empty()) {
        ueApp->SetStartTime(trafficStart);
        ueApp->SetStopTime(simStop);
        Simulator::Schedule(trafficStop, &UeTcpClient::StopGenerating, ueApp);
    } else {
        // Keep the legacy application unstarted; native sources supply their own transport samples.
        ueApp->SetStartTime(simStop+Seconds(1));
    }
    RadioTelemetry radio;
    if(sim.physicalTraces) radio.Connect(traces,sim,nr.ueNrNetDev,nr.gnbNetDev);
    std::vector<std::unique_ptr<DirectTraffic>> flows;
    if(!sim.directWorkload.empty()) {
        flows.push_back(std::make_unique<DirectTraffic>());
        const bool dl=sim.direction=="dl";
        flows.back()->Install(dl?baseStation:ue,dl?ue:baseStation,dl?nr.ueAddr:nr.bsAddr,
            sim.serverPort+1,sim.directWorkload,sim.transport,cfg.dataRate,cfg.packetSize,
            trafficStart,trafficStop,traces.directory+"/primary-application.csv");
        flows.back()->SetMetrics(traces.tcpCsv,recordStart,recordEnd);
    }
    for(uint32_t i=0;i<background.GetN();++i) {
        flows.push_back(std::make_unique<DirectTraffic>());
        flows.back()->Install(background.Get(i),baseStation,nr.bsAddr,10000+i,"cbr","udp",
            sim.backgroundRate,256,trafficStart+Seconds(1),trafficStop,
            traces.directory+"/background-"+std::to_string(i)+"-application.csv");
    }

    std::cout << "config metricsDir=" << traces.directory << '\n';
    std::cout << "config file=" << configPath << '\n';
    std::cout << "config transport=" << sim.transport << " port=" << sim.serverPort << '\n';
    std::cout << "config simTime=" << sim.simTime << "s warmUp=" << sim.warmUp
              << "s appDrain=" << sim.appDrain << "s (app " << trafficStart.GetSeconds() << ".."
              << trafficStop.GetSeconds() << " s, record " << recordStart.GetSeconds() << ".."
              << recordEnd.GetSeconds() << " s)\n";
    std::cout << "config topology: UE (NR UE) --LEO relay--> BS (ground gNB + app)\n";
    std::cout << "config satellite altitude=" << sim.satAltitudeKm
              << " km inc=" << sim.satInclinationDeg
              << " deg raan=0 deg orbitPhase=0 deg (initial first-relay phase, transparent payload)\n";
    std::cout << "config NR NTN scenario=" << sim.ntnScenario
              << " FDD dl=" << sim.dlFrequencyHz << " Hz/" << sim.dlBandwidthHz
              << " Hz ul=" << sim.ulFrequencyHz << " Hz/" << sim.ulBandwidthHz
              << " Hz (realisticPower legacy flag ignored; independent powers and total gains)\n";
    std::cout << "config BS offset from nadir north=" << sim.bsNorthOffsetKm
              << " km east=" << sim.bsEastOffsetKm << " km\n";
    std::cout << "config UE distance from BS=" << sim.ueDistanceM
              << " m mobility=" << (sim.receiverMobility ? "on" : "off") << '\n';
    std::cout << "config radio linkMarginDb=" << sim.linkMarginDb
              << " satEIRP=" << sim.satEIRP << " ueTxPower=" << sim.ueTxPower
              << " computeDelayUs=" << cfg.computeDelayUs << '\n';
    std::cout << "config addresses UE=" << nr.ueAddr << " BS=" << nr.bsAddr << '\n';
    std::cout << "config workload=" << (sim.directWorkload.empty()?AppWorkloadToString(cfg.workload):sim.directWorkload);
    if(sim.directWorkload.empty()) switch (cfg.workload)
    {
    case AppWorkload::Probe:
        std::cout << " traffic=" << UeTrafficTypeToString(cfg.trafficType)
                  << " peakRate=" << cfg.dataRate << " packetSize=" << cfg.packetSize << " B";
        if (cfg.trafficType == UeTrafficType::Cbr)
        {
            break;
        }
        std::cout << " onMean=" << cfg.onTime.GetSeconds()
                  << "s offMean=" << cfg.offTime.GetSeconds() << "s";
        if (cfg.trafficType == UeTrafficType::Bursty)
        {
            std::cout << " burstShape=" << cfg.burstShape << " packets=poisson";
        }
        break;
    case AppWorkload::File:
        std::cout << " size=lognormal mu=" << cfg.fileSizeMu << " sigma=" << cfg.fileSizeSigma
                  << " max=" << cfg.fileSizeMax << " B chunk=" << cfg.packetSize
                  << " B packetGap=exponential at " << cfg.dataRate
                  << " readingMean=" << cfg.fileReadingMean.GetSeconds() << "s";
        break;
    case AppWorkload::Rpc:
        std::cout << " req=" << cfg.rpcReqSize << " B object=pareto k=" << cfg.rpcObjectScale
                  << " a=" << cfg.rpcObjectShape << " max=" << cfg.rpcObjectMax
                  << " objects=geometric mean " << cfg.rpcObjectsMean << "+1"
                  << " objectGap=" << cfg.rpcObjectGap.GetSeconds()
                  << "s readingMean=" << cfg.rpcReadingMean.GetSeconds() << "s count="
                  << (cfg.rpcCount == 0 ? "until-stop" : std::to_string(cfg.rpcCount));
        break;
    case AppWorkload::Stream:
        std::cout << " frame=" << cfg.frameInterval.GetSeconds() << "s slices=" << cfg.slicesPerFrame
                  << " slice=pareto k=" << cfg.sliceScale << " a=" << cfg.sliceShape
                  << " max=" << cfg.sliceMax << " B gap=pareto k=" << cfg.sliceGapScale
                  << "s a=" << cfg.sliceGapShape << " max=" << cfg.sliceGapMax << "s";
        break;
    case AppWorkload::Iot:
        std::cout << " payload=uniform " << cfg.iotPayloadMin << ".." << cfg.iotPayloadMax
                  << " B interval=exponential mean " << cfg.iotInterval.GetSeconds() << "s";
        break;
    }
    else {
        std::cout<<" native=1 direction="<<sim.direction;
        if(sim.directWorkload=="voip")
            std::cout<<" generator=NGMN-VoIP speechBps=12200 silenceBps=750 activity=0.5";
        else if(sim.directWorkload=="iperf" && sim.transport=="tcp")
            std::cout<<" generator=BulkSend offeredRate=unpaced";
        else std::cout<<" generator=OnOff onRate="<<cfg.dataRate<<" packetSize="<<cfg.packetSize
                      <<" duty="<<(sim.directWorkload=="onoff"?0.5:1.0);
    }
    std::cout << '\n';

    Simulator::Stop(simStop);
    Simulator::Run();
    for(auto& flow:flows) flow->Finish();
    if(sim.physicalTraces) radio.Finish();
    std::cout << "result bent-pipe final feederDelayS="
              << nr.timingModel->GetFeederDelay().GetSeconds()
              << " serviceDelayS=" << nr.timingModel->GetServiceDelay().GetSeconds()
              << " oneWayDelayS=" << nr.timingModel->GetCurrentDelay().GetSeconds()
              << " totalTaS=" << nr.timingModel->GetTotalTimingAdvance().GetSeconds() << '\n';
    std::cout << "result visibility visible=" << nr.visibility->IsVisible()
              << " feederElevationDeg=" << nr.visibility->GetFeederElevationDeg()
              << " serviceElevationDeg=" << nr.visibility->GetServiceElevationDeg()
              << " blockedDl=" << nr.dlVisibilityFilter->GetBlockedTransmissions()
              << " blockedUl=" << nr.ulVisibilityFilter->GetBlockedTransmissions() << '\n';

    std::cout << "result handover completed=" << handover->Completed() << '\n';
    uint64_t boundaryAdjustments = 0;
    for (uint32_t bwp = 0; bwp < 2; ++bwp)
    {
        boundaryAdjustments += NrHelper::GetGnbPhy(nr.gnbNetDev.Get(0), bwp)
                                   ->GetSpectrumPhy()->GetNtnRxBoundaryAdjustments();
        for(uint32_t i=0;i<nr.ueNrNetDev.GetN();++i)
            boundaryAdjustments += NrHelper::GetUePhy(nr.ueNrNetDev.Get(i), bwp)
                                       ->GetSpectrumPhy()->GetNtnRxBoundaryAdjustments();
    }
    std::cout << "result ntnRxBoundaryAdjustments=" << boundaryAdjustments << " maxToleranceNs=" << 100 << '\n';

    // A connection failure is an observed network outcome. Retain all traces
    // and write the normal application report, including zero delivery.
    if (sim.directWorkload.empty())
        std::cout << "result application everConnected=" << ueApp->EverConnected() << '\n';

    const UeAppMetrics ueM = sim.directWorkload.empty()?ueApp->GetMetrics():flows.front()->GetMetrics();
    const BsAppMetrics bsM = bsApp->GetMetrics();
    const NrPhyMetrics phyM = nr.phyMetrics->GetMetrics();
    WriteRunMetrics(std::cout, nr.ueAddr, nr.bsAddr, ueM, bsM, phyM);
    std::ofstream summary(traces.summaryTxt);
    NS_ABORT_MSG_IF(!summary, "cannot open metric summary " << traces.summaryTxt);
    WriteRunMetrics(summary, nr.ueAddr, nr.bsAddr, ueM, bsM, phyM);

    std::ofstream appOut(traces.appTxt);
    NS_ABORT_MSG_IF(!appOut, "cannot open application output " << traces.appTxt);
    WriteAppOutcome(appOut, ueM);
    appOut<<"transport="<<sim.transport<<" workload="<<(sim.directWorkload.empty()?AppWorkloadToString(cfg.workload):sim.directWorkload)<<" direction="<<sim.direction<<'\n';

    Simulator::Destroy();
    return ueM.success ? 0 : 1;
}
