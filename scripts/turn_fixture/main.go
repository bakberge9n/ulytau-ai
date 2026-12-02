// Loopback-only TURN fixture for the Yellow Line Guard browser test.
package main

import (
	"log"
	"net"
	"os"
	"os/signal"
	"strconv"

	"github.com/pion/turn/v4"
)

func main() {
	port, err := strconv.Atoi(os.Getenv("YLG_TEST_TURN_PORT"))
	secret := os.Getenv("YLG_TEST_TURN_SECRET")
	if err != nil || port < 1024 || port > 65535 || secret == "" {
		log.Fatal("missing loopback TURN fixture settings")
	}
	const realm = "yellow-line-test"
	ip := net.IPv4(127, 0, 0, 1)
	relay := &turn.RelayAddressGeneratorStatic{RelayAddress: ip, Address: "127.0.0.1"}
	allow := func(_ net.Addr, peer net.IP) bool { return peer.IsLoopback() }
	config := turn.ServerConfig{
		Realm:       realm,
		AuthHandler: turn.LongTermTURNRESTAuthHandler(secret, nil),
	}
	switch os.Getenv("YLG_TEST_TURN_TRANSPORT") {
	case "", "udp":
		listener, err := net.ListenUDP("udp4", &net.UDPAddr{IP: ip, Port: port})
		if err != nil {
			log.Fatal(err)
		}
		config.PacketConnConfigs = []turn.PacketConnConfig{{
			PacketConn: listener, RelayAddressGenerator: relay, PermissionHandler: allow,
		}}
	case "tcp":
		listener, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: ip, Port: port})
		if err != nil {
			log.Fatal(err)
		}
		config.ListenerConfigs = []turn.ListenerConfig{{
			Listener: listener, RelayAddressGenerator: relay, PermissionHandler: allow,
		}}
	default:
		log.Fatal("unsupported TURN fixture transport")
	}
	server, err := turn.NewServer(config)
	if err != nil {
		log.Fatal(err)
	}
	defer server.Close()
	log.Print("Loopback TURN fixture ready")
	shutdown := make(chan os.Signal, 1)
	signal.Notify(shutdown, os.Interrupt)
	<-shutdown
}
