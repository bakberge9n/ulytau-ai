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
	udp, err := net.ListenUDP("udp4", &net.UDPAddr{IP: ip, Port: port})
	if err != nil {
		log.Fatal(err)
	}
	server, err := turn.NewServer(turn.ServerConfig{
		Realm:       realm,
		AuthHandler: turn.LongTermTURNRESTAuthHandler(secret, nil),
		PacketConnConfigs: []turn.PacketConnConfig{{
			PacketConn: udp,
			RelayAddressGenerator: &turn.RelayAddressGeneratorStatic{RelayAddress: ip, Address: "127.0.0.1"},
			PermissionHandler: func(_ net.Addr, peer net.IP) bool { return peer.IsLoopback() },
		}},
	})
	if err != nil {
		log.Fatal(err)
	}
	defer server.Close()
	log.Print("Loopback TURN fixture ready")
	shutdown := make(chan os.Signal, 1)
	signal.Notify(shutdown, os.Interrupt)
	<-shutdown
}
